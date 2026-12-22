# -*- coding: utf-8 -*-
"""分批交作业（0043）+ 全屏 / 收右栏 + 置顶工具栏卡顿修复 · 自包含检查。

需求原话（用户 2026-12-02）：

> 「学生交作业有可能分批交,目前需要将交作业改为添加"本次作业",每一次交的作业有其对应的
>   批改,如果将该次作业删除,其对应的继续批改一起删除.同时继续批改也要能独立被删除.
>   我常用的是就批改工作台,但是我希望不管是新工作台还是旧工作台,都能够放大(全屏),
>   也能将右侧栏收起来.
>   再修一下置顶的笔画工具栏,有时候会莫名卡顿,得刷新才能好,影响我使用.」

这个测试要守住的：

  · 一节课可以有多条 homeworks（0043 去掉 uq_homeworks_lesson），按 id 升序就是第 1/2 次。
  · 作业原件（lesson_files.homework_id）归属到某一次；删某次作业时它的原件与对应批改一起删，
    另一次的批改 / 打分 / 原件都不受影响。
  · 「继续批改」可以独立删除（DELETE /api/homework-grades/{gid}）：子表清干净、
    批改目录收走、已导出的存档保留（grade_id 置空）。
  · 建批改时 homework_id：显式传要校验同一课同一学生；不传但提交件都属于同一次就自动认。
  · 新 / 旧工作台都有全屏 + 收右栏；GradeMarkLayer 有 window 级 pointerup 兜底
    （丢 pointerup 后 drawing/dragState 永久残留 = 越拖越卡、刷新才好的根因）。

⚠️ 临时库必须在 import app.db 之前设好 —— engine 绑定在 import 时定死。
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.gettempdir()) / "shike_hw_batches_scratch"
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True, exist_ok=True)
os.environ["SHIKE_DB_PATH"] = str(TMP / "batches.db")
os.environ["SHIKE_DATA_DIR"] = str(TMP / "data")
os.environ["SHIKE_AUTO_BACKUP"] = "0"

from fastapi import HTTPException                        # noqa: E402
from sqlalchemy import select, text                      # noqa: E402

from app import config, migrate                          # noqa: E402
from app.db import SessionLocal, engine                  # noqa: E402
from app.models import (                                 # noqa: E402
    GradeArchive,
    Homework,
    HomeworkDim,
    HomeworkGrade,
    HomeworkGradeFile,
    HomeworkGradeItem,
    HomeworkGradeMark,
    HomeworkGradeRegion,
    HomeworkScore,
    Lesson,
    LessonFile,
    Student,
)
from app.routers import homeworks as hw_router            # noqa: E402
from app.routers import students as stu_router            # noqa: E402
from app.schemas import GradeIn, HomeworkIn               # noqa: E402
from app.services import grade_store, storage             # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FE = ROOT / "frontend"
fails: list[str] = []
total = 0


def check(name, actual, expected=None, detail=None):
    global total
    total += 1
    if expected is None:
        ok = bool(actual)
    else:
        ok = actual == expected
    if ok:
        print(f"  [OK ] {name}")
    else:
        msg = f"{name}: 实际 {actual!r} 期望 {expected!r}"
        if detail:
            msg += f" ({detail})"
        print(f"  [FAIL] {msg}")
        fails.append(name)


def truthy(name, cond, detail=""):
    check(name, bool(cond), True, detail)


def one(db, model, *where):
    return db.scalar(select(model).where(*where))


def raises(fn, code):
    try:
        fn()
    except HTTPException as e:
        return e.status_code == code, f"HTTP {e.status_code}"
    except grade_store.GradeError as e:
        return e.status == code, f"GradeError {e.status}"
    except Exception as e:                                  # noqa: BLE001
        return False, type(e).__name__
    return False, "没有报错"


def make_png(db, name: str, rel: str) -> LessonFile:
    p = config.UPLOAD_DIR / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    return p


def main() -> int:
    migrate.run_migrations(verbose=False)
    db = SessionLocal()
    try:
        # ------------------------------------------------------------ 建基础数据
        stu = Student(name="分批同学", status="active")
        stu2 = Student(name="另一个同学", status="active")
        db.add_all([stu, stu2])
        db.flush()
        lesson = Lesson(student_id=stu.id, start_at="2026-12-01T19:00", duration_min=60)
        lesson2 = Lesson(student_id=stu2.id, start_at="2026-12-01T20:00", duration_min=60)
        db.add_all([lesson, lesson2])
        db.commit()

        # ------------------------------------------------------------ ① 迁移 0043
        print("\n=== ① 迁移 0043：homeworks 可多条 + lesson_files.homework_id ===")
        sql = db.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='homeworks'")).scalar() or ""
        truthy("★ homeworks 不再有 uq_homeworks_lesson 唯一约束", "uq_homeworks_lesson" not in sql, sql[:200])
        idx = db.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='homeworks'"
        )).scalars().all()
        truthy("★ 改成了普通索引 idx_homeworks_lesson(lesson_id, id)", "idx_homeworks_lesson" in idx, str(idx))
        cols = [r[1] for r in db.execute(text("PRAGMA table_info(lesson_files)")).all()]
        truthy("★ lesson_files 加了 homework_id 列", "homework_id" in cols, str(cols))

        # ------------------------------------------------------------ ② 添加多次作业
        print("\n=== ② 添加本次作业（一节课多次）===")
        hw1 = hw_router.add_homework(lesson.id, HomeworkIn(status="submitted", note="第一次"), db)
        hw2 = hw_router.add_homework(lesson.id, HomeworkIn(status="late", note="补交"), db)
        truthy("★ 两次 POST 生成两条不同的 homework", hw1["id"] != hw2["id"], f'{hw1["id"]} / {hw2["id"]}')
        r = hw_router.get_homework(lesson.id, db)
        check("★ GET 返回 homeworks 两条", len(r["homeworks"]), 2)
        check("★ 按 id 升序 = 第 1/2 次", [h["id"] for h in r["homeworks"]], [hw1["id"], hw2["id"]])
        truthy("★ 每次带 seq / total", r["homeworks"][0].get("seq") == 1 and r["homeworks"][1].get("seq") == 2
               and r["homeworks"][1].get("total") == 2)
        truthy("★ 老键 homework 仍给最近一次（兼容）", (r.get("homework") or {}).get("id") == hw2["id"])

        # 原件归属
        f1 = LessonFile(lesson_id=lesson.id, name="a.png", stored="t/hw_a.png", role="homework")
        f2 = LessonFile(lesson_id=lesson.id, name="b.png", stored="t/hw_b.png", role="homework")
        db.add_all([f1, f2])
        db.commit()
        make_png(db, "a", f1.stored)
        make_png(db, "b", f2.stored)
        hw_router.patch_homework(hw1["id"], HomeworkIn(status="submitted", file_ids=[f1.id]), db)
        hw_router.patch_homework(hw2["id"], HomeworkIn(status="late", file_ids=[f2.id]), db)
        db.expire_all()
        check("★ 原件 f1 归到第 1 次", db.get(LessonFile, f1.id).homework_id, hw1["id"])
        check("★ 原件 f2 归到第 2 次", db.get(LessonFile, f2.id).homework_id, hw2["id"])
        r = hw_router.get_homework(lesson.id, db)
        check("★ 第 1 次的 files 里只有 f1",
              [x["id"] for x in r["homeworks"][0]["files"]], [f1.id])
        truthy("★ 同课文件不能同时挂到另一次（422）",
               raises(lambda: hw_router.patch_homework(hw2["id"], HomeworkIn(status="late", file_ids=[f1.id]), db), 422)[0])

        # ------------------------------------------------------------ ③ create_grade 认 homework_id
        print("\n=== ③ 建批改时 homework_id 的三种口径 ===")
        g1 = grade_store.create_grade(db, GradeIn(lesson_id=lesson.id, file_ids=[f1.id],
                                                  homework_id=hw1["id"]))
        check("★ 显式传 homework_id 就落库", g1.homework_id, hw1["id"])
        truthy("★★ 自动认：不传但提交件属于同一次", (
            lambda g: g.homework_id == hw2["id"]
        )(grade_store.create_grade(db, GradeIn(lesson_id=lesson.id, file_ids=[f2.id]))))
        # 别课的作业 + 属于别课的文件：报错应是「这次作业不是这节课的」422
        f_other = LessonFile(lesson_id=lesson2.id, name="z.png", stored="t/hw_z.png",
                             role="homework")
        hw_other = Homework(student_id=stu.id, lesson_id=lesson2.id, status="submitted")
        db.add_all([f_other, hw_other])
        db.commit()
        make_png(db, "z", f_other.stored)
        ok, d = raises(lambda: grade_store.create_grade(db, GradeIn(
            lesson_id=lesson2.id, file_ids=[f_other.id], homework_id=hw_other.id)), 422)
        truthy("★★ 显式传的作业不属于这节课 / 不是同一个学生 → 422", ok, d)

        # ------------------------------------------------------------ ④ 独立删一份批改
        print("\n=== ④ 继续批改可独立删除 ===")
        gid1, gid2 = g1.id, (db.scalar(select(HomeworkGrade).where(
            HomeworkGrade.homework_id == hw2["id"]))).id
        gdir = grade_store.grade_dir(gid1)
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / "p1.png").write_bytes(b"x")
        img_name = "t_mark_img.png"
        (config.GRADE_MARKS_DIR).mkdir(parents=True, exist_ok=True)
        (config.GRADE_MARKS_DIR / img_name).write_bytes(b"x")
        db.add(HomeworkGradeMark(grade_id=gid1, kind="image",
                                 image=grade_store.MARK_IMAGE_PREFIX + img_name))
        db.add(HomeworkGradeItem(id="item1", grade_id=gid1, seq=1, page_no=1))
        db.add(HomeworkGradeRegion(grade_id=gid1, page_no=1))
        db.add(HomeworkGradeFile(grade_id=gid1, name="a.png", role="submission"))
        db.add(GradeArchive(student_id=stu.id, grade_id=gid1, lesson_id=lesson.id,
                            archived_on="2026-12-01", name="存档.pdf", stored_name="存档.pdf",
                            rel_path="students/x/存档.pdf", kind="pdf"))
        db.commit()
        out = grade_store.delete_grade(db, gid1)
        truthy("★ 返回 ok + id", out.get("ok") is True and out.get("id") == gid1, str(out))
        truthy("★ 批改行已删", db.get(HomeworkGrade, gid1) is None)
        for mdl in (HomeworkGradeMark, HomeworkGradeItem, HomeworkGradeRegion, HomeworkGradeFile):
            left = db.scalars(select(mdl).where(mdl.grade_id == gid1)).all()
            check(f"★ {mdl.__tablename__} 的子行清干净", len(left), 0)
        truthy("★★ 批改目录连同页图一起收走", not gdir.exists())
        truthy("★★ 插在卷面上的图也删了", not (config.GRADE_MARKS_DIR / img_name).exists())
        arc = db.scalar(select(GradeArchive))
        truthy("★★★ 已导出的存档保留，grade_id 置空（另一份成果不连坐）",
               arc is not None and arc.grade_id is None)
        truthy("★★ 另一次作业的批改不受影响（还在）", db.get(HomeworkGrade, gid2) is not None)
        ok, d = raises(lambda: grade_store.delete_grade(db, gid1), 404)
        truthy("★ 再删一次 404（不是 500）", ok, d)

        # ------------------------------------------------------------ ⑤ 删一次作业连带删批改
        print("\n=== ⑤ 删某次作业 → 它对应的批改一起删，另一次不动 ===")
        # 再给第 2 次作业建一条批改
        g2b = grade_store.create_grade(db, GradeIn(lesson_id=lesson.id, file_ids=[f2.id],
                                                   homework_id=hw2["id"]))
        n_before = len(db.scalars(select(HomeworkGrade).where(
            HomeworkGrade.homework_id == hw2["id"])).all())
        hw_router.delete_homework_item(hw1["id"], db)
        truthy("★ 第 1 次作业行已删", db.get(Homework, hw1["id"]) is None)
        truthy("★ 它的原件行已删", db.get(LessonFile, f1.id) is None)
        truthy("★ 它的原件磁盘文件已删",
               not (config.UPLOAD_DIR / "t/hw_a.png").exists())
        truthy("★★ 它的批改（含独立创建过的）都删了",
               len(db.scalars(select(HomeworkGrade).where(
                   HomeworkGrade.homework_id == hw1["id"])).all()) == 0)
        truthy("★★ 第 2 次作业还在", db.get(Homework, hw2["id"]) is not None)
        check("★★ 第 2 次的批改一条不少", len(db.scalars(select(HomeworkGrade).where(
            HomeworkGrade.homework_id == hw2["id"])).all()), n_before)
        truthy("★★ 第 2 次的原件还在（行 + 磁盘）",
               db.get(LessonFile, f2.id) is not None and (config.UPLOAD_DIR / "t/hw_b.png").exists())
        r = hw_router.get_homework(lesson.id, db)
        check("★ 剩余 homeworks 只剩 1 条", len(r["homeworks"]), 1)

        # 删最后一次 → 全部清空 + 作业 txt 也清掉
        hw_router.delete_homework_item(hw2["id"], db)
        truthy("★★ 删完最后一次：作业批改清空",
               not db.scalars(select(HomeworkGrade).where(
                   HomeworkGrade.lesson_id == lesson.id)).all())
        truthy("★ 删完最后一次：homeworks 为空",
               not db.scalars(select(Homework).where(Homework.lesson_id == lesson.id)).all())

        # ------------------------------------------------------------ ⑥ students 时间线
        print("\n=== ⑥ 学生时间线返回 homeworks 列表 ===")
        h_a = hw_router.add_homework(lesson.id, HomeworkIn(status="submitted"), db)
        h_b = hw_router.add_homework(lesson.id, HomeworkIn(status="missing"), db)
        tl = stu_router.student_timeline(stu.id, db=db)
        row = [x for x in tl if x["lesson"]["id"] == lesson.id][0]
        check("★ 时间线每节课带 homeworks 两条", len(row.get("homeworks") or []), 2)
        truthy("★ 老键 homework 仍给最近一次", (row.get("homework") or {}).get("id") == h_b["id"])
        truthy("★ 未交不打分（homework_scores 不为 missing 造行）",
               not db.scalars(select(HomeworkScore).where(HomeworkScore.homework_id == h_b["id"])).all())

        # ------------------------------------------------------------ ⑦ SET NULL 兜底
        print("\n=== ⑦ 直接删 homework 行时原件 homework_id 置空（FK SET NULL） ===")
        lf3 = LessonFile(lesson_id=lesson.id, name="c.png", stored="t/hw_c.png", role="homework",
                         homework_id=h_a["id"])
        db.add(lf3)
        db.commit()
        db.delete(db.get(Homework, h_a["id"]))
        db.commit()
        db.expire_all()
        lf3_row = db.get(LessonFile, lf3.id)
        truthy("★ 原件行还在，homework_id 变 NULL",
               lf3_row is not None and lf3_row.homework_id is None,
               str(lf3_row and lf3_row.homework_id))

        # ------------------------------------------------------------ ⑧ 前端接线
        print("\n=== ⑧ 前端接线（新/旧工作台全屏收右栏、弹窗、学生页、卡顿修复）===")
        wb = (FE / "workbench.html").read_text(encoding="utf-8")
        spa = (FE / "src/views/HomeworkGrade.js").read_text(encoding="utf-8")
        css = (FE / "app.css").read_text(encoding="utf-8")
        ml = (FE / "src/components/GradeMarkLayer.js").read_text(encoding="utf-8")
        dlg = (FE / "src/components/HomeworkDialog.js").read_text(encoding="utf-8")
        sd = (FE / "src/views/StudentDetail.js").read_text(encoding="utf-8")
        api = (FE / "src/api.js").read_text(encoding="utf-8")

        # 新工作台
        for key in ("toggleFullscreen", "toggleRight", "rightCollapsed",
                    "isFullscreen", "wb-grade-focus",
                    "localStorage.getItem('shike.wbRightCollapsed')",
                    "v-show=\"!rightCollapsed\""):
            truthy(f"新工作台有 {key}", key in wb)
        truthy("新工作台顶栏有「⛶ 全屏」「◨ 收起右栏」按钮",
               "⛶ 全屏" in wb and "◨ 收起右栏" in wb)
        truthy("★★ 新工作台「全屏」是批改区铺满窗口（#app fixed 铺满），不是浏览器全屏",
               "body.wb-grade-focus #app" in wb and "position: fixed; inset: 0" in wb
               and "max-width: none" in wb and "wb-grade-focus" in wb)
        truthy("★★ 新工作台不调 requestFullscreen（用户澄清：不是网页/浏览器全屏）",
               ".requestFullscreen(" not in wb and "fullscreenchange" not in wb)
        # 旧工作台
        for key in ("toggleFullscreen", "toggleRight", "rightCollapsed", "grade-focus",
                    "localStorage.getItem('shike.hgRightCollapsed')"):
            truthy(f"旧工作台有 {key}", key in spa)
        truthy("★★ 旧工作台「全屏」走 .grade-focus 铺满视口，不是浏览器全屏",
               ":class=\"{ 'grade-focus': fullscreen }\"" in spa
               and ".requestFullscreen(" not in spa and "exitFullscreen(" not in spa)
        truthy("旧工作台模板给 grade-wrap 挂 right-collapsed",
               "class=\"grade-wrap\" :class=\"{ 'right-collapsed': rightCollapsed }\"" in spa)
        truthy("旧工作台顶栏也有「⛶ 全屏」「◨ 收起右栏」按钮",
               "⛶ 全屏" in spa and "◨ 收起右栏" in spa)
        truthy("★ 收右栏时右栏 display:none（不然卡片还会占下一行）",
               ".grade-wrap.right-collapsed .grade-right { display: none; }" in css)
        truthy("★ 旧工作台全屏时批改区 fixed 铺满、盖掉侧栏和页头",
               ".grade-focus { position: fixed; inset: 0" in css
               and ".grade-focus .page-head { display: none; }" in css)
        truthy("★ 学生页「本次作业」行有 .hw-item 样式", ".hw-item" in css and 'class="hw-item"' in sd)

        # 卡顿修复
        for key in ("addEventListener('pointerup', onWinUp)",
                    "addEventListener('pointercancel', onWinAbort)",
                    "addEventListener('blur', onWinAbort)",
                    "removeEventListener('pointerup', onWinUp)",
                    "removeEventListener('pointercancel', onWinAbort)",
                    "removeEventListener('blur', onWinAbort)"):
            truthy(f"★ GradeMarkLayer 有 window 级兜底 {key}", key in ml)
        truthy("★★ 丢了 pointerup 后 buttons===0 能自愈（onMove → onCancel）",
               "if (e.buttons === 0) { onCancel(); return; }" in ml)
        truthy("★★ dragTo / resizeTo 里也自愈结束拖动", ml.count("e.buttons === 0") >= 3)
        truthy("★ 非左键不开始画（但没 button 字段的合成事件照旧放过）",
               "typeof e.button === 'number' && e.button !== 0" in ml)
        # 弹窗 & 学生页 & api
        for key in ("homeworkApi.add", "homeworkApi.patch", "homeworkApi.removeItem", "file_ids",
                    "本次作业", "保存本次作业", "删除本次作业"):
            truthy(f"HomeworkDialog 有 {key}", key in dlg)
        for key in ("item.homeworks", "removeHomework", "removeUnfinished", "gradeApi.remove",
                    "＋ 添加本次作业"):
            truthy(f"StudentDetail 有 {key}", key in sd)
        for key in ("add: (lessonId, body)", "patch: (hid, body)", "removeItem: (hid)",
                    "remove: (gid)"):
            truthy(f"api.js 有 {key}", key in api)

        # 模板字面量不能夹反引号（零构建）
        if "template: `" in dlg:
            tpl = dlg.split("template: `", 1)[1].rsplit("`,", 1)[0]
            truthy("HomeworkDialog 模板段里没有反引号", "`" not in tpl)
        else:
            truthy("HomeworkDialog 模板段找到了", False)
        tpl2 = spa.split("  template: `")[1] if "  template: `" in spa else ""
        truthy("HomeworkGrade 模板段里没有反引号", tpl2 and tpl2.count("`") == 1, "反引号数量")
    finally:
        db.close()

    # 后端还有一条：homeworks 路由里确实有 LessonFile.role == "homework"（test_prep_files 老断言）
    src = (ROOT / "backend/app/routers/homeworks.py").read_text(encoding="utf-8")
    truthy("★ homeworks.py 仍保留 LessonFile.role == \"homework\" 判据",
           'LessonFile.role == "homework"' in src)

    print(f"\n共 {total} 项，失败 {len(fails)} 项")
    if fails:
        for f in fails:
            print("  - " + f)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
