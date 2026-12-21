# -*- coding: utf-8 -*-
"""学生作业：分次交作业的记录、作业维度、老师打分（0043 起支持一节课多次）。

设计要点（细节见 docs/学生作业上传与评分方案.md，那几件事是用户定过的）：

  · **独立于反馈**：作业能单独存在。老师可能只记「没交」，也可能先收了作业照片、
    隔天再写反馈、再补打分 —— 挂在 feedbacks 上会把两件事绑死。
  · **一节课可以有多份「本次作业」**（0043，用户 2026-12-02 提的分批交作业）：
    学生常常先交一部分、后面再补；每份各自状态 / 打分 / 原件 / 对应批改。
    界面入口叫「添加本次作业」，删某一次时它对应的批改（含继续批改）一起删。
  · **作业维度与课堂维度分开**（用户明确的「分开」）：这套维度独立于 ability_dims。
  · **未交不打分**：missing 只记状态。用 0 分记会把平均值与雷达图一起带偏，
    看起来像退步，而事实可能只是那天没写。
  · **评价不以文件为前提**（用户原话「有文件也可上传，无则不传」）：
    上传是可选的，界面上不许把它做成必填或强提示。
  · 作业原件复用 `lesson_files`（role='homework'）那套上传/抽文字/归档/清理，
    并通过 `lesson_files.homework_id` 归属到具体那一次作业（0043）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.orm import Session

from .. import config
from ..db import get_db
from ..models import (
    Homework,
    HomeworkDim,
    HomeworkGrade,
    HomeworkScore,
    Lesson,
    LessonFile,
    Student,
)
from ..schemas import DimIn, HomeworkIn
from ..services import grade_store, storage
from . import lesson_files

router = APIRouter(prefix="/api", tags=["homework"])

STATUS_LABEL = {"submitted": "已交", "late": "迟交", "missing": "未交"}
STATUS_OK = set(STATUS_LABEL)


def _lesson_or_404(db: Session, lid: int) -> Lesson:
    ls = db.get(Lesson, lid)
    if ls is None:
        raise HTTPException(404, "课时记录不存在")
    return ls


def _homework_or_404(db: Session, hid: int) -> Homework:
    hw = db.get(Homework, hid)
    if hw is None:
        raise HTTPException(404, "这次作业记录不存在")
    return hw


def _homeworks_of(db: Session, lid: int) -> list[Homework]:
    """这节课题名下所有「本次作业」，按交的先后（id 升序）。"""
    return list(
        db.scalars(
            select(Homework)
            .where(Homework.lesson_id == lid)
            .order_by(Homework.id)
        ).all()
    )


def _latest_homework(db: Session, lid: int) -> Homework | None:
    """最近一次作业 —— 只给老接口（PUT / DELETE 课时级那条）当兼容入口用。"""
    return db.scalar(
        select(Homework)
        .where(Homework.lesson_id == lid)
        .order_by(Homework.id.desc())
        .limit(1)
    )


def _dim_map(db: Session) -> dict[int, str]:
    rows = db.scalars(
        select(HomeworkDim).order_by(HomeworkDim.sort_order, HomeworkDim.id)
    ).all()
    return {d.id: d.name for d in rows}


def _score_rows(db: Session, homework_id: int) -> list[HomeworkScore]:
    return list(
        db.scalars(
            select(HomeworkScore)
            .where(HomeworkScore.homework_id == homework_id)
            .order_by(HomeworkScore.id)
        ).all()
    )


def _prev_scores(db: Session, ls: Lesson, exclude_hw_id: int | None = None) -> dict[int, int]:
    """各维度在**这次作业之前**最近一次的分数 —— 和课堂雷达同一套用意：
    没有「上次」这条线，一张孤立的雷达图家长看不出好还是不好。

    同课时可能有多份作业：对某一份（exclude_hw_id）只取它之前交的
    （同课 id 更小 / 更早的课）；不指定就取这节课题名下所有 + 更早的课里最新的。
    顺序按「课的时间 → 作业 id」倒序，第一次出现的就是该维度最近的一次。
    """
    if exclude_hw_id is None:
        cond = or_(Lesson.start_at < ls.start_at, Homework.lesson_id == ls.id)
    else:
        cond = or_(
            Lesson.start_at < ls.start_at,
            and_(Homework.lesson_id == ls.id, Homework.id < int(exclude_hw_id)),
        )
    rows = db.execute(
        select(HomeworkScore.dim_id, HomeworkScore.score)
        .join(Homework, Homework.id == HomeworkScore.homework_id)
        .join(Lesson, Lesson.id == Homework.lesson_id)
        .where(
            HomeworkScore.student_id == ls.student_id,
            cond,
        )
        .order_by(
            Lesson.start_at.desc(),
            Homework.id.desc(),
            HomeworkScore.id.desc(),
        )
    ).all()
    out: dict[int, int] = {}
    for dim_id, score in rows:      # 已按时间倒序：某维度第一次出现就是它最近的一次
        out.setdefault(dim_id, score)
    return out


def _serialize(db: Session, hw: Homework) -> dict:
    dims = _dim_map(db)
    return {
        "id": hw.id,
        "lesson_id": hw.lesson_id,
        "student_id": hw.student_id,
        "status": hw.status,
        "status_label": STATUS_LABEL.get(hw.status, hw.status),
        "note": hw.note or "",
        "scores": [
            {"dim_id": s.dim_id, "name": dims.get(s.dim_id, f"#{s.dim_id}"), "score": s.score}
            for s in _score_rows(db, hw.id)
        ],
        "created_at": hw.created_at,
        "updated_at": hw.updated_at,
    }


def _files_of(db: Session, hw: Homework) -> list[LessonFile]:
    """归属这一次作业的原件（按上传顺序）。"""
    return list(
        db.scalars(
            select(LessonFile)
            .where(
                LessonFile.lesson_id == hw.lesson_id,
                LessonFile.role == "homework",
                LessonFile.homework_id == hw.id,
            )
            .order_by(LessonFile.id)
        ).all()
    )


def _homework_dict(db: Session, ls: Lesson, hw: Homework, idx: int | None = None,
                   total: int | None = None) -> dict:
    out = _serialize(db, hw)
    out["files"] = [lesson_files._out(f) for f in _files_of(db, hw)]
    # 这一份自己的「上次分数」（改/补时界面上显示「上次 3」的参照）
    out["previous"] = _prev_scores(db, ls, hw.id)
    if idx is not None:
        out["seq"] = idx
        out["total"] = total or idx
        out["label"] = f"第 {idx} 次" if (total or 0) > 1 else "本次作业"
    return out


# ---------------------------------------------------------------- 作业维度
@router.get("/homework-dims")
def list_dims(include_inactive: bool = False, db: Session = Depends(get_db)):
    stmt = select(HomeworkDim).where(HomeworkDim.owner_id == config.OWNER_ID)
    if not include_inactive:
        stmt = stmt.where(HomeworkDim.active == 1)
    rows = db.scalars(stmt.order_by(HomeworkDim.sort_order, HomeworkDim.id)).all()
    return [
        {"id": d.id, "name": d.name, "curriculum_id": d.curriculum_id,
         "sort_order": d.sort_order, "active": d.active}
        for d in rows
    ]


@router.post("/homework-dims")
def create_dim(payload: DimIn, db: Session = Depends(get_db)):
    d = HomeworkDim(owner_id=config.OWNER_ID, **payload.model_dump())
    db.add(d)
    db.commit()
    return {"id": d.id}


@router.patch("/homework-dims/{dim_id}")
def patch_dim(dim_id: int, payload: DimIn, db: Session = Depends(get_db)):
    d = db.get(HomeworkDim, dim_id)
    if d is None:
        raise HTTPException(404, "维度不存在")
    d.name = payload.name
    d.curriculum_id = payload.curriculum_id
    d.sort_order = payload.sort_order
    db.commit()
    return {"ok": True}


@router.delete("/homework-dims/{dim_id}")
def delete_dim(dim_id: int, db: Session = Depends(get_db)):
    """停用而不是删除 —— 历史作业评分必须保留，否则趋势就断了（与能力维度同一道理）。"""
    d = db.get(HomeworkDim, dim_id)
    if d is None:
        raise HTTPException(404, "维度不存在")
    d.active = 0
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- 作业记录
@router.get("/lessons/{lid}/homework")
def get_homework(lid: int, db: Session = Depends(get_db)):
    """这节课的**所有**「本次作业」（0043 起可多份）+ 各自的作业原件清单。

    没有记录时 `homeworks` 为空（界面据此显示「还没记」，而不是「未交」——
    这两件事完全不同：没记 = 不知道，未交 = 明确没交）。
    """
    ls = _lesson_or_404(db, lid)
    stu = db.get(Student, ls.student_id)
    hws = _homeworks_of(db, lid)
    out_list = [_homework_dict(db, ls, h, i + 1, len(hws)) for i, h in enumerate(hws)]
    # 没归属到某一次作业的旧原件（历史上传了但没记录 / 记录被删而原件留下）：
    # 单独给出来，编辑弹窗不把它算进某一次，界面也不会把它弄丢。
    loose = list(
        db.scalars(
            select(LessonFile)
            .where(
                LessonFile.lesson_id == lid,
                LessonFile.role == "homework",
                LessonFile.homework_id.is_(None),
            )
            .order_by(LessonFile.id)
        ).all()
    )
    return {
        "homeworks": out_list,
        # 兼容老键：单份场景下就是那唯一一条（多份时给最近一次）。
        # 新前端读 homeworks；老缓存页面读到至少不会 500。
        "homework": out_list[-1] if out_list else None,
        "files": [lesson_files._out(f) for f in loose],
        # 作业**图文都收**：照片、截图、PDF、Word 都行。
        # 图片与文档的区别只是「有没有文字可抽」，不影响它是不是一份合格的作业。
        "accept": lesson_files.file_text.ACCEPT_WITH_IMAGES,
        "supported": lesson_files.file_text.SUPPORTED_NOTE_ANY,
        "rel_dir": storage.dated_rel(stu, ls) if stu else "",
        "status_options": [{"value": k, "label": v} for k, v in STATUS_LABEL.items()],
        # 打分参照：各维度上次的作业分（界面显示「上次 3」，和课堂评分同一用意）
        "previous": _prev_scores(db, ls),
    }


def _attach_files(db: Session, ls: Lesson, hw: Homework, file_ids: list[int] | None) -> None:
    """把这次作业带哪些原件对齐到 `file_ids`（None = 不动归属）。

    校验每份都必须是**这节课的作业原件**，且不能已经是另一次作业的文件；
    原来挂在这份上但不在名单里的先解绑（不删文件 —— 删文件走 lesson-files 接口）。
    """
    if file_ids is None:
        return
    ids = list(dict.fromkeys(int(x) for x in file_ids))
    files = []
    for fid in ids:
        f = db.get(LessonFile, fid)
        if f is None or f.lesson_id != ls.id or f.role != "homework":
            raise HTTPException(422, f"文件 #{fid} 不是这节课的作业原件")
        if f.homework_id not in (None, hw.id):
            raise HTTPException(422, f"文件「{f.name}」已经属于另一次作业")
        files.append(f)
    db.execute(
        update(LessonFile)
        .where(LessonFile.lesson_id == ls.id, LessonFile.role == "homework",
               LessonFile.homework_id == hw.id)
        .values(homework_id=None)
    )
    for f in files:
        f.homework_id = hw.id
    db.flush()


def _apply_homework(db: Session, ls: Lesson, hw: Homework, payload: HomeworkIn) -> None:
    status = (payload.status or "").strip()
    if status not in STATUS_OK:
        raise HTTPException(422, f"不认识的状态 {payload.status!r}"
                                 f"（可选：{'、'.join(STATUS_OK)}；不用记就删掉这条作业）")
    hw.status = status
    hw.note = payload.note or ""
    db.flush()

    # 与 feedbacks 的 ability_scores 同一路数：**带了字段就整组替换**（空列表 = 清除），
    # 没带才保留。用 `if payload.scores:` 会让「把分全部取消」变成「不动」，旧分留在库里，
    # 然后静默出现在雷达图与文件夹里的 txt 快照里。
    #
    # 未交（missing）单独一条路：**不写分、并把旧分清掉**。
    # ⚠️ 这里不能写成「先按上面那条 add、再 delete」—— 试过，结果是「未交 + 4 分」并存：
    #    批量 delete 用的是 SQL、而刚 add 的对象还在 session 里，两者的先后不如直觉可靠。
    #    干脆在这一支里根本不 add，就没有顺序问题。
    if status == "missing":
        db.execute(delete(HomeworkScore).where(HomeworkScore.homework_id == hw.id))
    elif "scores" in payload.model_dump(exclude_unset=True):
        db.execute(delete(HomeworkScore).where(HomeworkScore.homework_id == hw.id))
        for item in payload.scores:
            db.add(
                HomeworkScore(
                    owner_id=config.OWNER_ID,
                    homework_id=hw.id,
                    student_id=ls.student_id,
                    dim_id=item.dim_id,
                    score=item.score,
                )
            )
    _attach_files(db, ls, hw, payload.file_ids)


@router.post("/lessons/{lid}/homework")
def add_homework(lid: int, payload: HomeworkIn, db: Session = Depends(get_db)):
    """**添加本次作业**（0043 起每点一次就是新的一份，不再 upsert 覆盖上一次）。

    关于 status：只接受 submitted / late / missing。
    「没布置 / 不用记」的语义是**不添加 / 删掉那一条**（DELETE），不是存一个空状态。
    """
    ls = _lesson_or_404(db, lid)
    status = (payload.status or "").strip()
    if status not in STATUS_OK:
        raise HTTPException(422, f"不认识的状态 {payload.status!r}"
                                 f"（可选：{'、'.join(STATUS_OK)}；不用记就不添加）")
    hw = Homework(owner_id=config.OWNER_ID, student_id=ls.student_id, lesson_id=lid)
    db.add(hw)
    db.flush()
    _apply_homework(db, ls, hw, payload)
    db.commit()
    out = _serialize(db, hw)
    # 归档目录里同步一份 txt（与反馈同一用意：翻文件夹时看得见文字，不只是照片）
    out["archive_txt"] = _write_homework_txt(db, ls)
    return out


@router.patch("/homework-items/{hid}")
def patch_homework(hid: int, payload: HomeworkIn, db: Session = Depends(get_db)):
    """改某一次作业（状态 / 打分 / 备注 / 它带哪些原件）。"""
    hw = _homework_or_404(db, hid)
    ls = _lesson_or_404(db, hw.lesson_id)
    _apply_homework(db, ls, hw, payload)
    db.commit()
    out = _serialize(db, hw)
    out["archive_txt"] = _write_homework_txt(db, ls)
    return out


@router.put("/lessons/{lid}/homework")
def upsert_homework(lid: int, payload: HomeworkIn, db: Session = Depends(get_db)):
    """老入口兼容：改最近一次作业，没有就新建。

    新界面走 `POST /lessons/{lid}/homework`（添加本次作业）与
    `PATCH /homework-items/{hid}`（改某一次）。保留这条只为旧缓存页面/旧脚本不 404，
    语义与「改最近一次」一致 —— 不再有「一节课一条」的覆盖语义。
    """
    ls = _lesson_or_404(db, lid)
    hw = _latest_homework(db, lid)
    if hw is None:
        return add_homework(lid, payload, db)
    return patch_homework(hw.id, payload, db)


def _delete_one(db: Session, ls: Lesson, hw: Homework) -> None:
    """删一次作业：连它的打分、它的原件、以及**对应它的批改（继续批改）**一起删。

    ⚠️ 批改正被删的时候可能还在跑：`grade_store.delete_grade` 会先立终止旗；
    `grade_archives` 里已经导出的 PDF 保留（那是另一份成果，grade_id 置空）。
    ⚠️ 顺序：先删批改（它们引用 lesson_files / 依赖 grade 行），再删原件行与磁盘文件。
    """
    hid = int(hw.id)
    grades = list(
        db.scalars(select(HomeworkGrade).where(HomeworkGrade.homework_id == hid)).all()
    )
    for g in grades:
        grade_store.delete_grade(db, g.id)      # 自己 commit

    # 原件：记下磁盘路径 → 删行 → 提交 → 删盘
    files = _files_of(db, hw)
    rels = [f.stored for f in files if f.stored]
    for f in files:
        db.delete(f)
    db.execute(delete(HomeworkScore).where(HomeworkScore.homework_id == hid))
    db.delete(hw)
    db.commit()
    if rels:
        storage.unlink_rels(rels)


@router.delete("/homework-items/{hid}")
def delete_homework_item(hid: int, db: Session = Depends(get_db)):
    """删掉某一次「本次作业」—— 它对应的批改 / 继续批改一起删（用户 2026-12-02 要求）。"""
    hw = _homework_or_404(db, hid)
    ls = _lesson_or_404(db, hw.lesson_id)
    _delete_one(db, ls, hw)
    if _homeworks_of(db, ls.id):
        _write_homework_txt(db, ls)
    else:
        stu = db.get(Student, ls.student_id)
        if stu is not None:
            storage.unlink_rels([storage.homework_txt_rel(stu, ls)])
    return {"ok": True, "id": hid}


@router.delete("/lessons/{lid}/homework")
def delete_homework(lid: int, db: Session = Depends(get_db)):
    """老入口兼容：整块撤掉这节课的**全部**作业记录（仍按单份的规则连批改一起删）。

    删单独某一次请用 `DELETE /api/homework-items/{hid}`。
    原件随它所属的那次作业一起删（见 `_delete_one`）；没归属任何一次作业的旧原件
    仍然保留 —— 不在这里连坐。
    """
    ls = db.get(Lesson, lid)
    if ls is None:
        return {"ok": True}
    for hw in _homeworks_of(db, lid):
        _delete_one(db, ls, hw)
    stu = db.get(Student, ls.student_id)
    if stu is not None:
        storage.unlink_rels([storage.homework_txt_rel(stu, ls)])
    return {"ok": True}


# ---------------------------------------------------------------- 学生作业雷达
@router.get("/students/{sid}/homework-radar")
def homework_radar(sid: int, db: Session = Depends(get_db)):
    """最新一次 vs 上一次的**作业**雷达（按维度各自回溯，与课堂雷达同一算法）。

    只看打过分的记录：missing（未交）没有分数，自然不参与 ——
    这正是「未交不打分」这条设计在数据上的体现。
    0043 起同一节课可能有多份作业：每份都算一次，统计口径不变。
    """
    stu = db.get(Student, sid)
    if stu is None:
        raise HTTPException(404, "学生不存在")
    dims = list(
        db.scalars(
            select(HomeworkDim)
            .where(HomeworkDim.owner_id == config.OWNER_ID, HomeworkDim.active == 1)
            .order_by(HomeworkDim.sort_order, HomeworkDim.id)
        ).all()
    )
    scores = list(
        db.scalars(
            select(HomeworkScore)
            .where(HomeworkScore.student_id == sid)
            .order_by(HomeworkScore.created_at, HomeworkScore.id)
        ).all()
    )
    history: dict[int, list[int]] = {}
    for s in scores:
        history.setdefault(s.dim_id, []).append(s.score)
    rows = []
    for d in dims:
        seq = history.get(d.id, [])
        rows.append({
            "dim_id": d.id,
            "name": d.name,
            "latest": seq[-1] if seq else None,
            "previous": seq[-2] if len(seq) >= 2 else None,
            "count": len(seq),
        })
    # 顺手给「交了没交」的概览：家长沟通里最先要说的就是这个
    hws = list(db.scalars(select(Homework).where(Homework.student_id == sid)).all())
    counts = {k: 0 for k in STATUS_LABEL}
    for h in hws:
        counts[h.status] = counts.get(h.status, 0) + 1
    return {
        "dims": rows,
        "has_data": any(r["latest"] is not None for r in rows),
        "status_counts": counts,
        "total": len(hws),
    }


# ---------------------------------------------------------------- txt 快照
def _build_homework_txt(ls: Lesson, student_name: str, dims: dict[int, str],
                        items: list[dict]) -> str:
    """这节课**所有**「本次作业」的一份纯文本。**不复制导出模块那套排版** ——
    作业没有家长稿那种格式，这里只要「翻文件夹时看得懂」：
    谁、哪天、交没交、打了什么分、老师写了什么。

    items: [{hw, scores, prev}]（按 id 升序）。一份时保持原来的排版；
    多份时每份前面加「【第 N 次作业】」分隔。
    """
    lines = ["作业情况", "=" * 24]
    meta = f"学生：{student_name}　　时间：{(ls.start_at or '').replace('T', ' ')}"
    if ls.topic:
        meta += f"　　内容：{ls.topic}"
    lines += [meta]
    multi = len(items) > 1
    for i, it in enumerate(items):
        hw = it["hw"]
        scores = it["scores"]
        prev = it["prev"]
        if multi:
            lines += ["", f"【第 {i + 1} 次作业】{STATUS_LABEL.get(hw.status, hw.status)}"]
        else:
            lines += ["", f"【状态】{STATUS_LABEL.get(hw.status, hw.status)}"]
        if scores:
            if multi:
                lines += ["", "【作业评分】"]
            else:
                lines += ["", "【作业评分】"]
            for s in scores:
                name = dims.get(s.dim_id, f"#{s.dim_id}")
                back = prev.get(s.dim_id)
                lines.append(f"· {name}：{s.score} / 5" + (f"（上次 {back}）" if back else ""))
        if (hw.note or "").strip():
            lines += ["", "【批改备注】", hw.note.strip()]
    return "\n".join(lines).rstrip() + "\n"


def _write_homework_txt(db: Session, ls: Lesson) -> dict:
    """把这节课的作业情况（所有「本次作业」）同步成归档目录里的一份 txt。

    与反馈 txt 快照同一套路数：**覆盖**同一份（不是 _2、_3 越存越多）、
    写失败如实回报但不影响保存、`utf-8-sig` 让记事本/微信不乱码。
    """
    stu = db.get(Student, ls.student_id)
    if stu is None:
        return {"ok": False, "reason": "学生不存在"}
    rel = storage.homework_txt_rel(stu, ls)
    p = storage.safe_join(rel)
    if p is None:
        return {"ok": False, "reason": "归档路径不合法"}
    try:
        dims = _dim_map(db)
        items = [
            {"hw": h, "scores": _score_rows(db, h.id), "prev": _prev_scores(db, ls, h.id)}
            for h in _homeworks_of(db, ls.id)
        ]
        txt = _build_homework_txt(ls, stu.name or "", dims, items)
        p.parent.mkdir(parents=True, exist_ok=True)
        # utf-8-sig：带 BOM，Windows 记事本/Excel 打开中文才不乱码（与导出的 txt 一致）
        p.write_bytes(txt.encode("utf-8-sig"))
    except OSError as e:
        return {"ok": False, "reason": f"{type(e).__name__}: {e}", "path": rel}
    return {"ok": True, "path": rel, "bytes": len(txt.encode("utf-8-sig"))}
