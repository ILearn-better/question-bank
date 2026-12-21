# -*- coding: utf-8 -*-
"""作业批改的 **I/O 层**：建任务、逐页批改、老师改动落库、标注增删。

边界（docs/AI批改作业-实现计划.md §8）：
  · 本文件**不调模型** —— 那是 `services/grade_ai.py`（并行开发中），这里只按
    `recognize_page(png_path, ctx)` 的签名去调，缺文件时如实失败，不抛 500。
  · 本文件**不认识 HTTP** —— 那是 `routers/homework_grades.py`。业务错误一律抛
    `GradeError`，由路由翻成状态码。
  · 本文件是**唯一**决定「一页怎么变成 N 道题」的地方。

三条和这个功能绑死、改错就不会报错只会慢慢烂掉的不变量：

  1. **`total` / `done` / `failed` 记的是页数，不是题目数**（同 `batch_page` 的坑）。
     一页出 0 道题也算这一页 done —— 空白页确实被读完了。
  2. **进度与逐题结果是两件事**：`status='running'` 时 items 是半截的；
     跑完是 `reviewing`（等人看），老师点确认才是 `done`。
     **没确认前任何地方都不该把这里的结果当定论**，所以确认前绝不回填 `score` 汇总。
  3. **改转写文本 = 旧判定作废**（`_invalidate_transcription`）。这是
     `transcription_version` 存在的唯一理由，别在别处"顺手"改 `student_answer`。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import Session

from .. import config, taxonomy
from ..adapters import pdf as pdf_adapter
from ..db import SessionLocal
from ..models import (
    GradeArchive,
    Homework,
    HomeworkGrade,
    HomeworkGradeFile,
    HomeworkGradeItem,
    HomeworkGradeMark,
    HomeworkGradeRegion,
    Lesson,
    LessonFile,
    Question,
    Student,
)
from ..schemas import (
    GradeConfirmIn,
    GradeIn,
    GradeItemPatch,
    GradeMarkIn,
    GradeMarkPatch,
    GradeRegionsPut,
    GradeSetupPatch,
    GradeToBankIn,
)
from . import grade_basis, images, knowledge, storage

# 页 = 一次模型调用。并发数与 batch_page 同一个量级：再高只是把模型的限流打满。
WORKERS = 3
# 一次批改最多多少页。这不是模型限制，是**成本与等待**的护栏：
# 一份作业几十页多半是选错文件（整套练习册），等十分钟不如先问一句。
MAX_PAGES = 30

VERDICTS = ("correct", "partial", "wrong", "blank", "ungradable")

# ---------------------------------------------------------------- 一题一区域
# 裁切时框向外扩多少（单位是 0~1000 的归一化坐标，12 ≈ 纸面 1.2%）。
# 为什么要外扩：老师画框会贴着字画，正好切掉笔画的上缘/下缘（尤其是分数线、
# 根号的上横线）；不同学生的照片还有平移，拷过来的框本来就偏。
# 宁可多带一点页边 —— 多带的空白模型会忽略，切掉的笔画是永久丢失。
REGION_PAD = 12

# 框太小就当没画（0~1000 制下 20 ≈ 纸面 2%）。比这更小的框裁出来只是一团糊字，
# 送模型等于花钱买一个「读不清」。
REGION_MIN_SIDE = 20

# 单页最多几个框。与 MAX_ITEMS_PER_PAGE 同量级：正常一页 10~40 题。
MAX_REGIONS_PER_PAGE = 60

# 一次补发多少条标注（批改页本地草稿队列的上限，与前端 gradeDraft.MAX_MARKS 同值）。
# 设上限不是怕模型，是怕「本机攒了三个月没发出去的东西」一次性灌进来。
MAX_MARKS_PER_BATCH = 200

# 裁出来的小块放大上限。放太大只是把 JPEG 噪声一起放大、还更贵；
# 4 倍足够把 300px 宽的一小块提到 1200px（模型实际吃的是 GRADE_MAX_EDGE）。
REGION_MAX_ZOOM = 4.0

# 跨页题拼接时，PDF 点 → 像素的放大倍数。A4 宽 595pt × 3 ≈ 1785px；
# 两段竖拼后高度约 4000px，再由 grade_ai 统一压到 GRADE_MAX_EDGE，
# 于是每段大约还有 1100px 高 —— 仍明显优于整页判（整页 2200 高要摊给一整页）。
REGION_PDF_ZOOM = 3.0

# 跨页拼接的两段之间留的白缝（像素）。不留缝会让人以为「上一段最后一行
# 和下一段第一行是同一行」，模型也容易把两段的字连成一句。
REGION_GAP = 8

# 可以直接当"一页"渲染的图片格式（与 routers/documents.py 的 PAGE_IMAGE_EXTS 同制）。
# 不进那个常量是分层问题：services 不该 import routers。
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def _is_image_name(name: str) -> bool:
    return Path(str(name or "")).suffix.lower() in _IMAGE_EXTS


class GradeError(Exception):
    """业务错误。`message` 是给老师看的人话，路由层原样放进 `detail`。

    ⚠️ 参数顺序是 **(status, message)** —— 全文件 31 处调用都是这个顺序，
    别改成 (message, status)：那样每个错误的状态码都会变成一句中文，
    FastAPI 拿它当 status_code 时会直接炸。
    """

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 路径
def grade_dir(gid: int) -> Path:
    """这份批改自己的目录（粘贴的答案文本 + 页图缓存）。

    ⚠️ **缓存必须按 gid 分目录**：`render_page` 的缓存名是 `p{pno}.png`，
    不同任务共用目录会直接串页（第二份作业的第 1 页命中第一份的图）。
    这里再往下按**文件**分一层，理由一样：一次交两张照片，两张都有"第 1 页"。
    """
    return config.UPLOAD_DIR / "grades" / str(int(gid))


def _page_cache_dir(gid: int, file_id: int) -> Path:
    return grade_dir(gid) / "pages" / f"f{int(file_id)}"


# ---------------------------------------------------------------- 小工具
def _json_list(raw: str | None) -> list:
    """库里 tags/flags/geo 都是 TEXT，读出来一律 list（坏数据当空表，别让渲染整页崩）。"""
    try:
        v = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _json_dict(raw: str | None) -> dict:
    """同 `_json_list`，只是要的是对象（labels 用）。坏数据一律当空，绝不抛。"""
    try:
        v = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _num(v) -> float | None:
    """分数：**缺数据就是 None，绝不用 0**。0 分和"没判"混成一个数会带偏正确率。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _qtype(v) -> str | None:
    v = (str(v or "")).strip()
    return v if v in taxonomy.QTYPES else None


def _verdict(v) -> str:
    """不认识的判定一律落 `ungradable` —— 落进 `wrong` 就开始冤枉人了。"""
    v = str(v or "").strip().lower()
    return v if v in VERDICTS else "ungradable"


def _confidence(v) -> str:
    v = str(v or "").strip().lower()
    return v if v in taxonomy.CONFIDENCES else "low"


# 「这一块是什么」（0030）。**空字符串是合法值**：整页口径不产这个字段，
# 老记录也没有 —— 界面见到空就什么都不显示。
BLOCK_KINDS = ("question", "header", "section", "footer", "blank", "other")


def _labels_of(v) -> dict:
    """落库前再收一道口子（提示词那边 `grade_ai._labels` 已经归一过一次）。

    为什么要两道：提示词是**别人写的模型输出**经过 `_item_from_obj` 来的；但
    `patch_item` / 以后可能的导入路径也会碰到这个字段。落库这一层是底线 ——
    只有这一层能保证「表里存的 labels 一定是「四个短字符串键」的形式」，
    界面上才敢直接遍历渲染，不用再写一遍防御。
    """
    from app.services import grade_ai                    # 迟导入：避免循环 import

    if not isinstance(v, dict):
        return {}
    out: dict[str, str] = {}
    for k in grade_ai.LABEL_KEYS:
        val = v.get(k)
        if not isinstance(val, str):
            continue
        val = val.strip()[:24]
        if val:
            out[k] = val
    stage = out.get("stage", "")
    if stage and stage not in grade_ai.LABEL_STAGES:
        out.pop("stage", None)
    return out


def _block_kind(v) -> str:
    """模型说的「这块是什么」。**不认识就归空，不猜**。

    为什么不像 `_verdict` 那样给个兜底值：
      · 猜成 `question` → 「这块像页脚」的提示消失，老师又看不到线索了；
      · 猜成 `header` / `section` → 界面会建议跳过，正好丢掉一道真题。
    空值在界面上等于「模型没说」，这才是诚实的表达。
    """
    v = str(v or "").strip().lower()
    return v if v in BLOCK_KINDS else ""


# ---------------------------------------------------------------- 序列化
def _modes_list(grade: HomeworkGrade) -> list[str]:
    """条件集合按**固定顺序**给前端（`["key","rubric"]`），前端据此勾复选框。

    顺序固定不是洁癖：`set` 的迭代顺序每次进程都可能不同，
    界面上的勾选顺序跟着抖一下，看着像「自己变了」。
    """
    m = grade_basis.modes_of(grade)
    return [x for x in grade_basis.CONDITIONS if x in m]


def brief(grade: HomeworkGrade) -> dict:
    """列表用的简报：**不含 items**（一节课几十条批改，带 items 会把响应撑成几 MB）。"""
    return {
        "id": grade.id,
        "student_id": grade.student_id,
        "lesson_id": grade.lesson_id,
        # 这份批改对应哪一次「本次作业」（0043 起一份作业一次批改；老记录可为空）
        "homework_id": grade.homework_id,
        "status": grade.status,
        "answer_mode": grade.answer_mode,
        "basis_modes": _modes_list(grade),
        "total": grade.total,
        "done": grade.done,
        "failed": grade.failed,
        "score": grade.score,
        "full_score": grade.full_score,
        "error": grade.error or "",
        "created_at": grade.created_at,
        "finished_at": grade.finished_at,
        "reviewed_at": grade.reviewed_at,
        # 最后一次「保存进度」（0042）。前端打开这一页时把「已保存 HH:MM」恢复成它 ——
        # 老师上次存到几点、这次接着改，靠的就是这一行（断点续改的锚点）。
        "progress_at": grade.progress_at,
    }


def file_dict(f: HomeworkGradeFile, db: Session | None = None) -> dict:
    """一条文件行给前端的样子。

    0034 之后 `files` 里混着两类东西：学生的**提交件**（引用 lesson_files）
    和老师传的**判定依据**（自落盘 + text 列）。所以要多给三样：
      · `lesson_file_id` —— 提交件才有，前端据此知道原件的出处；
      · `chars` —— 抽出来多少字；
      · `preview` —— 开头一小段，老师能确认「传的是不是这份」。
    **必须给出 `chars`**：一份读不出字的依据（扫描版 PDF）模型其实看不见，
    界面得据此提醒；只列个文件名，老师会以为已经给过答案了。
    """
    chars = len(f.text or "")
    if not chars and f.lesson_file_id and db is not None:
        lf = db.get(LessonFile, f.lesson_file_id)
        chars = int(getattr(lf, "chars", 0) or 0) if lf is not None else 0
    return {
        "id": f.id,
        "name": f.name,
        "role": f.role,
        "kind": f.kind,
        "size_bytes": f.size_bytes,
        "pages": f.pages,
        "lesson_file_id": f.lesson_file_id,
        "chars": chars,
        "preview": (f.text or "")[:160],
    }


def item_dict(it: HomeworkGradeItem) -> dict:
    return {
        "id": it.id,
        "seq": it.seq,
        "page_no": it.page_no,
        "q_no": it.q_no,
        "qtype": it.qtype,
        "stem": it.stem,
        "student_answer": it.student_answer,
        "correct_answer": it.correct_answer,
        "verdict": it.verdict,
        "score": it.score,
        "full_score": it.full_score,
        "basis": it.basis,
        "confidence": it.confidence,
        "kp_name": it.kp_name,
        "tags": _json_list(it.tags),
        "error_reason": it.error_reason,
        "flags": _json_list(it.flags),
        # 图上读到的东西。**必须给前端**：没有它，老师无法核对「模型说有直角符号」
        # 到底是不是真有，而这条已经从「一律不采信」改成「可作判定依据」了。
        "figure_note": it.figure_note or "",
        # 模型对「这块是什么」的判断 + 尾部情况（0030）。
        # 界面上是两句提示，不参与判定 —— 判错一块等于丢一道题，宁可让老师自己点。
        "block_kind": it.block_kind or "",
        "tail_note": it.tail_note or "",
        # 分类标签（0031）：学段 / 体系 / 知识点 / 考法。界面上并排显示成一行标签。
        "labels": _labels_of(_json_dict(it.labels)),
        "status": it.status,
        "question_id": it.question_id,
    }


def mark_dict(m: HomeworkGradeMark) -> dict:
    return {
        "id": m.id,
        "item_id": m.item_id,
        "page_no": m.page_no,
        "kind": m.kind,
        "geo": _json_list(m.geo),
        "points": _json_list(m.points),
        "text": m.text,
        # 0039：老师在卷面上插入的图片（只有 kind="image" 才有）。URL 形态与题干 image 一致，
        # 前端 `<img :src>` 直接用，不需要再拼前缀。
        "image": m.image or "",
        "color": m.color,
        "width": float(m.width or 0),
        "created_by": m.created_by,
    }


def detail(db: Session, grade: HomeworkGrade) -> dict:
    out = brief(grade)
    items = db.scalars(
        select(HomeworkGradeItem)
        # 只给**显示中的那一代**（0038）。重批期间库里会同时躺着上一代与这一轮，
        # 不筛就会两批题并排出现；而筛的依据是 grade.item_run 这个指针，不是"最新的"，
        # 所以重批没成功之前，老师看到的始终是上一次那份完整结果。
        .where(HomeworkGradeItem.grade_id == grade.id,
               HomeworkGradeItem.run_no == int(grade.item_run or 0))
        .order_by(HomeworkGradeItem.seq, HomeworkGradeItem.id)
    ).all()
    files = db.scalars(
        select(HomeworkGradeFile)
        .where(HomeworkGradeFile.grade_id == grade.id)
        .order_by(HomeworkGradeFile.id)
    ).all()
    marks = db.scalars(
        select(HomeworkGradeMark)
        .where(HomeworkGradeMark.grade_id == grade.id)
        .order_by(HomeworkGradeMark.page_no, HomeworkGradeMark.id)
    ).all()
    out["items"] = [item_dict(i) for i in items]
    out["files"] = [file_dict(f, db) for f in files]
    out["marks"] = [mark_dict(m) for m in marks]
    # 老师画的「一题一区域」框。有框的页按框逐题批，没框的页保持整页一次判。
    out["regions"] = list_regions(db, grade.id)
    # 整页不送 AI 的页号（0030）。界面上要能一眼看到「这几页不看」，
    # 否则老师会以为漏批了 —— 与「按块跳过」放在同一个返回里，前端一处对齐。
    out["skipped_pages"] = skipped_pages_of(grade)
    # pages 是 total 的别名：前端按 1..pages 逐张去取 /page/{pno}。
    # 不另立第二套"总页数"概念 —— 两个字段各存一份，迟早有一个忘更新。
    out["pages"] = grade.total
    # 判定依据的原文，给批改页回显用（老师切到「AI 自己解」时也要能看见自己填过的答案，
    # 所以这里**不受 answer_mode 影响** —— respect_mode=False）。
    out["answer_text"], out["rubric_text"] = _answer_texts(db, grade, respect_mode=False)
    # 答案/细则**引用的文件**与**真正的图片**。前端要能回显「这次用的是哪张照片」——
    # 只给文字的话，老师传了照片却看到答案框空着，会以为没生效。
    out["answer_file_ids"] = [
        int(f.lesson_file_id) for f in files
        if f.lesson_file_id and f.role in ("answer", "rubric")
    ]
    out["answer_images"] = _answer_images(db, grade)
    return out


def list_grades(db: Session, lesson_id: int | None = None) -> list[dict]:
    stmt = select(HomeworkGrade).where(HomeworkGrade.owner_id == config.OWNER_ID)
    if lesson_id is not None:
        stmt = stmt.where(HomeworkGrade.lesson_id == int(lesson_id))
    rows = db.scalars(stmt.order_by(HomeworkGrade.id.desc())).all()
    return [brief(g) for g in rows]


def get_grade(db: Session, gid: int) -> HomeworkGrade:
    g = db.get(HomeworkGrade, int(gid))
    if g is None:
        raise GradeError(404, "批改记录不存在")
    return g


# ---------------------------------------------------------------- 建任务
def _lesson_file(db: Session, fid: int, lesson_id: int, what: str) -> LessonFile:
    lf = db.get(LessonFile, int(fid))
    if lf is None:
        raise GradeError(404, f"{what}（文件 #{fid}）不存在")
    if lf.lesson_id != lesson_id:
        raise GradeError(422, f"{what}「{lf.name}」不属于这节课")
    if not (lf.stored or "").strip():
        raise GradeError(422, f"{what}「{lf.name}」在磁盘上没有原件")
    return lf


def _stored_path(lf: LessonFile) -> Path | None:
    return storage.safe_join(lf.stored)


def _page_count(lf: LessonFile) -> int:
    """这份提交件有几页。**在这里算而不是信 `lesson_files.pages`**：
    那个字段是抽文字时顺手记的，图片类压根没抽（pages 是 NULL），而批改的进度是按页算的。
    PDF 问适配层，图片天然是 1 页（pymupdf 打开图片就是单页文档）。
    """
    suffix = Path(lf.name or lf.stored or "").suffix.lower()
    path = _stored_path(lf)
    if path is None or not path.exists():
        raise GradeError(422, f"提交件「{lf.name}」的原件不在磁盘上了，请重新上传")
    if suffix == ".pdf":
        try:
            return max(1, int(pdf_adapter.page_count(str(path))))
        except Exception as e:                       # noqa: BLE001
            raise GradeError(422, f"「{lf.name}」打不开（{type(e).__name__}: {e}）") from e
    if suffix in _IMAGE_EXTS:
        return 1
    # Word / PPT 这类没有现成的页面视图（要拉起 Word 转 PDF），一期不做。
    # **明说**而不是偷偷跳过 —— 悄悄少一份提交件，老师会以为批过了。
    raise GradeError(
        422,
        f"「{lf.name}」这种格式暂时不能按页批改（需要 PDF 或照片）。"
        "Word 可以先另存成 PDF 再交。",
    )


def _add_answer_text_file(db: Session, grade: HomeworkGrade, text: str, role: str, name: str) -> None:
    """把老师**粘贴**的答案/细则落成 grade 目录下的一个小 txt。

    为什么走文件行而不是加列：`homework_grades` 没有 answer_text/rubric_text 两列
    （契约里也没有，加列等于要动迁移），而 `homework_grade_files` 本来就有
    `role='answer'|'rubric'` + `stored`。落成 txt 还有个好处：老师在文件夹里翻得到。
    """
    d = grade_dir(grade.id)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{role}.txt"
    p.write_bytes(text.encode("utf-8-sig"))          # 带 BOM：记事本打开中文不乱码
    body = text.encode("utf-8-sig")
    db.add(HomeworkGradeFile(
        owner_id=config.OWNER_ID, grade_id=grade.id, lesson_file_id=None,
        name=name, stored=storage.rel(p), role=role, kind="text",
        size_bytes=len(body), pages=0,
    ))


def create_grade(db: Session, payload: GradeIn) -> HomeworkGrade:
    """建一次批改任务。**只建不跑** —— 跑是 `POST /{gid}/run`。

    为什么不建完就地开跑：批改要花几十秒到几分钟，前端得先拿到 gid 才能跳转、
    才能轮询。而且"建了不跑"这个中间态本身有用（先选好文件，回头再点批）。
    """
    lesson = db.get(Lesson, payload.lesson_id)
    if lesson is None:
        raise GradeError(404, "课时记录不存在")

    sub_ids = list(dict.fromkeys(int(x) for x in payload.file_ids))
    if not sub_ids:
        raise GradeError(422, "还没选要批的作业文件")
    sub_files = [_lesson_file(db, fid, lesson.id, "提交件") for fid in sub_ids]

    # ★ 这份批改对应哪一次「本次作业」（0043 分批交作业）：
    #   ① 显式传了 homework_id → 校验它属于这一课的同一个学生；
    #   ② 没传但提交件都归属同一次作业 → 自动认那一次（老入口/新建批改页选照片时省一步）；
    #   ③ 都不满足 → 留空（「先批了、再补记交没交」的老口径仍然成立）。
    hw_id = payload.homework_id
    if hw_id is not None:
        hw = db.get(Homework, int(hw_id))
        if hw is None:
            raise GradeError(404, "这次作业记录不存在")
        if hw.lesson_id != lesson.id or hw.student_id != lesson.student_id:
            raise GradeError(422, "这次作业不是这节课的")
    else:
        owners = {int(lf.homework_id) for lf in sub_files if lf.homework_id}
        hw_id = owners.pop() if len(owners) == 1 else None
    ans_files = [_lesson_file(db, fid, lesson.id, "答案文件")
                 for fid in dict.fromkeys(int(x) for x in payload.answer_file_ids)]

    answer_text = (payload.answer_text or "").strip()
    rubric_text = (payload.rubric_text or "").strip()
    modes = grade_basis.parse_modes(payload.basis_modes)
    if "key" in modes and not (answer_text or ans_files):
        raise GradeError(422, "选了「按我给的答案判定」，但答案还是空的 —— 粘一段文字，或传一份答案文件")
    if "rubric" in modes and not (rubric_text or ans_files):
        raise GradeError(422, "选了「按我的评分细则判定」，但细则还是空的 —— 每步多少分、什么情况扣分，得写下来")
    # 答案文件要么**能读出文字**，要么是**图片**（走视觉通道）。
    # 都不是就当场拦住：一份既没文字、又没法当图看的文件等于没给答案，
    # 而模型会退回"自己解题"却仍然显示「按老师答案判」—— 那是拿错标准批学生。
    # （2026-10 起放行图片：`_answer_images` 会把图真的送进模型，
    #   不再是「说按老师答案判、其实没看见答案」。）
    for lf in ans_files:
        if (lf.text or "").strip() or _is_image_name(lf.name):
            continue
        raise GradeError(
            422,
            f"答案文件「{lf.name}」里没有可读的文字"
            f"（{lf.reason or '这种格式不抽文字'}）—— 请粘贴文字，或直接传一张答案照片",
        )

    total = sum(_page_count(lf) for lf in sub_files)
    if total > MAX_PAGES:
        raise GradeError(422, f"一次最多批 {MAX_PAGES} 页，这次选了 {total} 页。请分批批改。")

    grade = HomeworkGrade(
        owner_id=config.OWNER_ID,
        student_id=lesson.student_id,
        lesson_id=lesson.id,
        homework_id=hw_id,
        curriculum_id=payload.curriculum_id,
        status="queued",                    # 建了就等着，跑不跑由 /run 决定
        answer_mode=grade_basis.encode_modes(modes),   # ai / key / rubric / key+rubric
        total=total, done=0, failed=0,
        error="",
        created_at=_now(),
    )
    db.add(grade)
    db.flush()                              # 先拿 id：目录名与文件行都要用它

    grade.dir_rel = storage.rel(grade_dir(grade.id))
    grade_dir(grade.id).mkdir(parents=True, exist_ok=True)

    # 提交件**引用不复制**：学生交的照片早就在「交作业」那一步归档过了，
    # 同一张照片在磁盘上只该有一份。stored 留空就是这个意思（下面读的时候回查 lesson_files）。
    for lf in sub_files:
        db.add(HomeworkGradeFile(
            owner_id=config.OWNER_ID, grade_id=grade.id, lesson_file_id=lf.id,
            name=lf.name, stored="", role="submission", kind=lf.kind,
            size_bytes=lf.size_bytes or 0, pages=_page_count(lf),
        ))
    # 答案/细则：粘贴的文字落 txt，引用的文件同样只引用。
    # rubric 模式下这批文件是**细则**，不是答案 —— 两者在 ctx 里走不同字段。
    # 只勾了细则 → 这批文件就是细则；其余情况（含两个都勾）落到 answer，
    # 细则那边由老师在上传时自己选 role（`basisRole`）。
    ans_role = "rubric" if modes == {"rubric"} else "answer"
    if answer_text:
        _add_answer_text_file(db, grade, answer_text, "answer", "答案（粘贴）")
    if rubric_text:
        _add_answer_text_file(db, grade, rubric_text, "rubric", "评分细则（粘贴）")
    for lf in ans_files:
        db.add(HomeworkGradeFile(
            owner_id=config.OWNER_ID, grade_id=grade.id, lesson_file_id=lf.id,
            name=lf.name, stored="", role=ans_role, kind=lf.kind,
            size_bytes=lf.size_bytes or 0, pages=lf.pages or 0,
        ))

    db.commit()
    return grade


def patch_setup(db: Session, gid: int, payload: GradeSetupPatch) -> HomeworkGrade:
    """开批**之前**改「判定依据」（A1 已定：答案是老师给的，不是模型自己编的）。

    为什么需要这个口子：老师点「AI 批改」时手上还没有填答案的地方 —— 他是跳到批改页、
    看过页图之后才决定「这次按我的答案判」。所以必须允许**建完再补**，
    否则 A1 那个决定在界面上就没有落脚点。

    硬规则：**只有还没批出结果时能改**（queued / failed 且 done == 0）。
    已经批出结果再换依据，那批结果就是"按旧标准批的"，
    必须走「重新批改」把它清掉重来 —— 否则老师会以为依据改了、其实判定还是旧的。
    """
    grade = get_grade(db, gid)
    _assert_setup_editable(grade)

    if payload.basis_modes is not None:
        grade.answer_mode = grade_basis.encode_modes(payload.basis_modes)

    # 只重写「粘贴的那份」，引用的 lesson_files 不动（那是另一批行，由 create 负责）
    if payload.answer_text is not None:
        _drop_pasted(db, grade, "answer")
        if payload.answer_text.strip():
            _add_answer_text_file(db, grade, payload.answer_text.strip(), "answer", "答案（粘贴）")
    if payload.rubric_text is not None:
        _drop_pasted(db, grade, "rubric")
        if payload.rubric_text.strip():
            _add_answer_text_file(db, grade, payload.rubric_text.strip(), "rubric", "评分细则（粘贴）")

    # 换/补**引用文件**（答案照片、细则照片、答案 PDF）。整份替换，粘贴的 txt 不动 ——
    # 它们是老师刚敲的字，跟这批文件是两回事。
    if payload.answer_file_ids is not None:
        db.execute(delete(HomeworkGradeFile).where(
            HomeworkGradeFile.grade_id == grade.id,
            HomeworkGradeFile.role.in_(("answer", "rubric")),
            HomeworkGradeFile.lesson_file_id.is_not(None),
        ))
        _modes = (grade_basis.parse_modes(payload.basis_modes) if payload.basis_modes is not None
                  else grade_basis.modes_of(grade))
        ans_role = "rubric" if _modes == {"rubric"} else "answer"
        for fid in dict.fromkeys(int(x) for x in payload.answer_file_ids):
            lf = _lesson_file(db, fid, grade.lesson_id, "答案文件")
            if not ((lf.text or "").strip() or _is_image_name(lf.name)):
                raise GradeError(
                    422,
                    f"答案文件「{lf.name}」里没有可读的文字（{lf.reason or '这种格式不抽文字'}）"
                    "—— 请粘贴文字，或直接传一张答案照片",
                )
            db.add(HomeworkGradeFile(
                owner_id=config.OWNER_ID, grade_id=grade.id, lesson_file_id=lf.id,
                name=lf.name, stored="", role=ans_role, kind=lf.kind,
                size_bytes=lf.size_bytes or 0, pages=lf.pages or 0,
            ))

    db.flush()
    # ⚠️⚠️ 这里**故意不查 `_missing_basis`**（2026-10-21 真浏览器测出来的死锁）：
    #
    #    老师看到的顺序是「先切模式、再传依据」（依据那一栏在模式下面），而且
    #    前端在一个条件都没勾时**不许上传**（传上去也没去处，会当场拦下）。
    #    两边一夹：
    #        切到 key —— 需要先有依据 —— 被拒；
    #        传依据 —— 需要先切到 key —— 被拒。
    #    结果是这个功能整体用不了，且只表现为「切了又自动跳回去」。
    #
    #    「切了 key 但还没传」是一个**正当的过渡态**：界面会显示
    #    「还没传依据（点开始批改会被拦）」，`launch()` 那道门也照样拦得住
    #    （依据后来被删光的情况只有它管得到）。所以校验只留在开批那一处。
    #    **不许在这里再补一道** —— 补了就又把老师锁死在 AI 模式里。
    db.commit()
    return grade


def _drop_pasted(db: Session, grade: HomeworkGrade, role: str) -> None:
    """删掉某个 role 下**粘贴出来的**那几行，连磁盘上的 txt 一起。

    ⚠️ 判据是 `_is_pasted_row`，**不能只看 `lesson_file_id is None`**：
    0034 起，老师上传的依据文件（答案 PDF / 答案照片 / 细则 Excel）同样是
    自落盘、同样没有 lesson_file_id。按老写法删「粘贴的那几行」，
    会把刚传上来的答案整批删掉、连原件一起 unlink —— 而且不报错。
    只删粘贴那两行还有第二个理由：引用的 `lesson_files` 是另一份归档原件，
    删了会连带把人家上传的文件抹掉。
    """
    rows = db.scalars(
        select(HomeworkGradeFile).where(
            HomeworkGradeFile.grade_id == grade.id,
            HomeworkGradeFile.role == role,
        )
    ).all()
    for f in rows:
        if not _is_pasted_row(f):
            continue
        if (f.stored or "").strip():
            p = storage.safe_join(f.stored)
            if p is not None and p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass          # 删不掉文件不影响逻辑：行删了就再也不会被读到
        db.delete(f)


# ---------------------------------------------------------------- 判定依据（文件那一半）
# 一条判定依据 = 一行 `homework_grade_files`（role = answer / rubric）。
# 三种来源并存，界面上一律叫「判定依据」：
#   · 老师**粘贴**的文字 → `_add_answer_text_file` 落的 `answer.txt` / `rubric.txt`；
#   · 老师**上传**的图片 / PDF / Word / Excel → 本段落的 `add_basis_file`，原件落
#     `<grade dir>/basis/`，抽出来的正文进 `text` 列（0034）；
#   · 引用 `lesson_files` 的老记录（旧版批改页传的答案照片）—— 只读，不动。
_PASTED_BASENAMES = ("answer.txt", "rubric.txt")


def _is_pasted_row(f: HomeworkGradeFile) -> bool:
    """这一行是「老师粘贴的文字」吗（`_add_answer_text_file` 落的那两个 txt）。

    ⚠️ 判据是**文件名**，不是「有没有 lesson_file_id」：0034 起上传的依据文件
    同样自落盘、同样没有 lesson_file_id，用后者会把上传件当成粘贴件删掉。
    `_add_answer_text_file` 永远只写 `answer.txt` / `rubric.txt` 这两个名字，
    所以这个判据是确定的（改那边的文件名时必须一起改这里）。
    """
    if f.lesson_file_id:
        return False
    return Path(str(f.stored or "")).name in _PASTED_BASENAMES


def _assert_setup_editable(grade: HomeworkGrade) -> None:
    """开批之前才允许动判定依据。**批过就锁住**。

    理由：那批判定是按旧依据批出来的。改了依据却留着旧判定，比不改更糟 ——
    老师以为换了标准，实际上结果还是旧标准算的。要换就点「重新批改」。
    """
    if grade.done or grade.status not in ("queued", "failed"):
        raise GradeError(422, "这份已经开始批过了 —— 改判定依据请点「重新批改」（会重跑一遍）")


def _missing_basis(db: Session, grade: HomeworkGrade) -> str:
    """勾了条件、但那一类依据是空的：返回缺的条件列表（`[]` = 不缺）。

    **规则只在这里一处**，唯一的调用点是 `launch()`（真开批那一刻）。
    ⚠️ `patch_setup()` **故意不调用它**：勾条件那一步要求「依据已经存在」，
    会跟「AI 基准下不许上传」互锁，老师永远勾不上（详见那里的注释）。

    两个条件可以同时勾，所以返回值是**列表**而不是单个字符串：
    缺哪个说哪个，别让老师修好一个又挨一次 422。
    """
    modes = grade_basis.modes_of(grade)
    if not modes:
        return []
    key_text, rub_text = _answer_texts(db, grade)
    imgs = _answer_images(db, grade)
    missing: list[str] = []
    if "key" in modes and not (key_text or imgs["answer"]):
        missing.append("key")
    if "rubric" in modes and not (rub_text or imgs["rubric"]):
        missing.append("rubric")
    return missing


# 条件 → 人话。文案只在这里一处，launch 与前端提示用同一套名字。
MODE_TITLE = {"key": "按我给的答案判定", "rubric": "按我的评分细则判定"}
_MODE_WHAT = {"key": "答案", "rubric": "评分细则"}


def _missing_basis_msg(missing: list[str]) -> str:
    """把「缺什么」写成一句老师看得懂的话（缺几个就说几个，别只说第一个）。"""
    what = "、".join(_MODE_WHAT[m] for m in missing)
    if len(missing) == 1:
        head = f"勾了「{MODE_TITLE[missing[0]]}」，"
    else:
        head = "两个条件都勾了，"
    return f"{head}但{what}还是空的 —— 先传一份再开始批改"


def basis_dir(gid: int) -> Path:
    """这份批改的「判定依据」目录。

    刻意放在批改自己的目录下、**不进 lesson_files**：一份答案 PDF 若混进
    「交作业」清单，下次建批改时会被默认勾上当学生作业批（那是真会发生的错）。
    """
    return grade_dir(int(gid)) / "basis"


def basis_dict(db: Session, f: HomeworkGradeFile) -> dict:
    """给界面的一条依据。`kind`/`chars`/`text_warn` 是「模型到底看不看得见」的判据。"""
    d = file_dict(f, db)
    d["pasted"] = _is_pasted_row(f)
    # 读不出字、又不是图片 → 模型其实看不见它。界面必须明说（不能只列个文件名）。
    d["text_warn"] = ("" if d["kind"] == "image" or d["chars"] else
                      "这份没读出文字，模型看不见里面的内容")
    return d


def add_basis_file(db: Session, gid: int, role: str, filename: str,
                   data: bytes) -> dict:
    """收一份判定依据。返回 `{"file": …, "note": …}`。

    校验顺序是**先全部校验、最后才落盘**：类型 → 空文件 → 大小 → 份数。
    反过来的话，一份超限的文件会先躺在磁盘上，然后这条请求 422 ——
    老师重试一次就多一份垃圾文件，谁也不会来清。

    `note` 非空 = 收下了但抽不出文字（扫描版 PDF 之类），界面要如实显示：
    静默收下一份模型看不见的依据，比直接拒绝更糟 —— 老师会以为已经按他的答案判了。
    """
    grade = get_grade(db, gid)
    _assert_setup_editable(grade)
    if role not in ("answer", "rubric"):
        raise GradeError(422, f"role 只能是 answer / rubric（收到 {role!r}）")

    name = Path(str(filename or "")).name or "basis"      # 只取文件名，防路径穿越
    if grade_basis.is_legacy_xls(name):
        raise GradeError(422, "老式 .xls 读不了 —— 请在 Excel 里「另存为」.xlsx 或 .csv 再传")
    if grade_basis.kind_of(name) is None:
        raise GradeError(
            422,
            f"判定依据不收这种格式（{Path(name).suffix or '无扩展名'}）。{grade_basis.SUPPORTED_NOTE}")
    if not data:
        raise GradeError(422, f"「{name}」是空文件 —— 重新选一次吧")
    if len(data) > grade_basis.MAX_BASIS_BYTES:
        mb = grade_basis.MAX_BASIS_BYTES // 1024 // 1024
        raise GradeError(
            422, f"「{name}」太大了（超过 {mb}MB）—— 答案/细则一般不会这么大，确认一下选错文件没有")

    used = int(db.scalar(
        select(func.count()).select_from(HomeworkGradeFile).where(
            HomeworkGradeFile.grade_id == grade.id,
            HomeworkGradeFile.role.in_(("answer", "rubric")),
        )
    ) or 0)
    if used >= grade_basis.MAX_BASIS_FILES:
        raise GradeError(
            422,
            f"判定依据最多 {grade_basis.MAX_BASIS_FILES} 份，这份已经有 {used} 份了"
            " —— 先在列表里删掉几份再传")

    d = basis_dir(grade.id)
    d.mkdir(parents=True, exist_ok=True)
    ext = Path(name).suffix.lower()
    # 落盘名洗一遍（中文名、表情、`..` 都可能出现在上传文件名里），重名加 _2。
    stored_name = storage.unique_name(
        d, storage.safe_token(Path(name).stem, "basis") + ext)
    p = d / stored_name
    p.write_bytes(data)

    info = grade_basis.extract(p, name)
    row = HomeworkGradeFile(
        owner_id=config.OWNER_ID, grade_id=grade.id, lesson_file_id=None,
        name=name, stored=storage.rel(p), role=role, kind=info["kind"] or "",
        size_bytes=len(data), pages=0, text=info["text"] or "",
    )
    db.add(row)
    db.commit()
    return {"file": basis_dict(db, row), "note": info["note"] or ""}


def delete_basis_file(db: Session, gid: int, fid: int) -> dict:
    """删一份判定依据（行 + 磁盘原件）。

    已批过的不能删：删完库里 mode 还是「按我的答案判」，那份任务就变成了
    「说按老师答案判、其实没有答案」—— 只能走「重新批改」。
    """
    grade = get_grade(db, gid)
    _assert_setup_editable(grade)
    f = get_basis_row(db, gid, fid)
    rel = f.stored
    lesson_file_id = f.lesson_file_id
    grade_dir_ = grade_dir(grade.id)
    db.delete(f)
    db.commit()
    # 只删自己那份原件。引用 lesson_files 的老记录**不碰** ——
    # 那是「交作业」里同一份文件，删了会把学生交的作业一起抹掉。
    if rel and not lesson_file_id:
        storage.unlink_rels([rel], stop=grade_dir_)
    return {"ok": True}


def get_basis_row(db: Session, gid: int, fid: int) -> HomeworkGradeFile:
    """取一行依据，**顺带确认它确实属于这份批改**。

    ⚠️ 归属不对一律 404（不是 403）：状态码不该告诉人家「这条记录存在，只是你没权限」。
    预览原件、看正文、删除都走这一处，别各写一份判据。
    """
    grade = get_grade(db, gid)
    f = db.get(HomeworkGradeFile, fid)
    if f is None or f.grade_id != grade.id or f.role not in ("answer", "rubric"):
        raise GradeError(404, "这份判定依据不在这份批改里")
    return f


def basis_raw_path(db: Session, gid: int, fid: int) -> tuple[Path, str]:
    """取回一份依据的**原件**（预览 / 下载）。返回 (磁盘路径, 原始文件名)。"""
    f = get_basis_row(db, gid, fid)
    p: Path | None = None
    if f.lesson_file_id:
        lf = db.get(LessonFile, f.lesson_file_id)
        if lf is not None:
            p = storage.safe_join(lf.stored)
    elif (f.stored or "").strip():
        p = storage.safe_join(f.stored)
    if p is None or not p.exists() or not p.is_file():
        raise GradeError(404, "这份依据的原件已经不在磁盘上了 —— 删掉它重传一份吧")
    return p, (f.name or p.name)


# ---------------------------------------------------------------- 一题一区域
def region_dict(r: HomeworkGradeRegion) -> dict:
    q = (r.q_no or "").strip()
    return {
        "id": r.id,
        "page_no": int(r.page_no or 1),
        "seq": int(r.seq or 0),
        "seg": int(r.seg or 0),
        "q_no": q,
        # 给老师看、也写进提示词帮模型定位。**不参与题号绑定**（绑定看 q_no）。
        # 同一个 seq 的几段 label 相同 —— 它们本来就是同一道题。
        "label": q or str(int(r.seq or 0) + 1),
        "box": _json_list(r.box),
        # 这一段「不送 AI」。只是别送模型，框还留着（0030）。
        "skipped": bool(int(r.skipped or 0)),
    }


def _regions_of(db: Session, gid: int) -> list[HomeworkGradeRegion]:
    return list(db.scalars(
        select(HomeworkGradeRegion)
        .where(HomeworkGradeRegion.grade_id == int(gid))
        .order_by(HomeworkGradeRegion.seq, HomeworkGradeRegion.seg,
                  HomeworkGradeRegion.page_no, HomeworkGradeRegion.id)
    ).all())


def list_regions(db: Session, gid: int) -> list[dict]:
    return [region_dict(r) for r in _regions_of(db, gid)]


def _seg_key(seg: dict) -> tuple:
    """拼接顺序的排序键：先页、再上边、最后段号。

    为什么不信前端给的 `seg`：段序是**几何事实**（谁在上面谁在前面），
    让界面去维护它，迟早出现「两段 seg 都是 0」或「seg=2 却画在 seg=1 上面」。
    后端按坐标重排，前端只管「哪几段是同一题」。
    """
    box = seg.get("box") or [0, 0, 0, 0]
    try:
        top = float(box[1])
    except (TypeError, ValueError, IndexError):
        top = 0.0
    return (int(seg.get("page_no") or 1), top, int(seg.get("seg") or 0))


def blocks_of(db: Session, gid: int) -> list[dict]:
    """把「段」聚合成「题」：**一道题 = `seq` 相同的 1..N 段**（可跨页）。

    这是与批量录题 `blocks` 对齐的地方：那边也是「一段或多段合成一道题」，
    只不过那边要的是录进题库的题目，这边要的是一条判定 ——
    管道相同，喂进去的内容和要回来的形状不同。

    返回按 `seq` 排序的块列表，每块：
        seq / q_no / label / segments[{page_no, box, seg}] / pages / cross_page
    """
    groups: dict[int, list] = {}
    for r in _regions_of(db, gid):
        groups.setdefault(int(r.seq or 0), []).append(r)

    out: list[dict] = []
    for seq in sorted(groups):
        segs = [region_dict(r) for r in groups[seq]]
        segs.sort(key=_seg_key)
        q_no = next((s["q_no"] for s in segs if s["q_no"]), "")
        pages = [s["page_no"] for s in segs]
        out.append({
            "seq": seq,
            "q_no": q_no,
            "label": q_no or str(seq + 1),
            # seg 重排成 0..n-1：前端给的值只当提示，真正顺序由几何决定。
            "segments": [{**s, "seg": i} for i, s in enumerate(segs)],
            "pages": pages,
            "cross_page": len(set(pages)) > 1,
            # 「这一题不送 AI」。`put_regions` 已经把同一题的几段写成一致的值，
            # 这里用 all() 是为了绝不因为一半的标记而漏批一整题。
            "skipped": all(bool(s.get("skipped")) for s in segs),
        })
    return out


def blocks_by_page(db: Session, gid: int) -> dict[int, list[dict]]:
    """{起始页: [块, …]}。

    **块归它的第一段所在页** —— 跨页题只在起始页那一个线程里处理，
    否则两页线程都会去批同一道题，结果互相覆盖。
    """
    out: dict[int, list[dict]] = {}
    for b in blocks_of(db, gid):
        first = b["segments"][0]["page_no"] if b["segments"] else 1
        out.setdefault(int(first), []).append(b)
    return out


def regions_by_page(db: Session, gid: int) -> dict[int, list[dict]]:
    """{页号: [段, …]}。**保留扁平口径**：给「只想知道哪页有段」的调用方用。"""
    out: dict[int, list[dict]] = {}
    for r in _regions_of(db, gid):
        out.setdefault(int(r.page_no or 1), []).append(region_dict(r))
    return out


def _apply_skips(by_page: dict[int, list[dict]], skip_pages: set[int]) -> tuple[dict, set]:
    """把「不送 AI」从块表里摘掉，返回 (还要批的块, 不许再批的页)。

    返回值里那个**页面集合**是这条逻辑的关键，不是顺手带的：

      · 某页的块全被标了跳过 → 这一页不能再走「没块 = 整页一次判」的老口径，
        否则「我把这页所有块都设成不判」的结果是**整页送给模型**，正好相反。
      · 整页跳过的页也不能走那条路。
    所以两者都要单独记下来，由调用方提交一个空结果占住 done 计数
    （不占的话 done 永远追不上 total，任务卡在 running）。

    ⚠️ 页跳过只影响「**从这一页开始**」的块。一道跨页题从第 2 页开始、下半段在第 3 页，
       把第 3 页设为不看**不会**拦住它 —— 那半段是这道题的一部分，只批一半更糟。
       界面上「页不看」的说明也是这么写的。
    """
    out: dict[int, list[dict]] = {}
    noop: set[int] = set()
    for pno, blocks in (by_page or {}).items():
        pno = int(pno)
        if pno in skip_pages:
            continue
        kept = [b for b in blocks if not b.get("skipped")]
        if kept:
            out[pno] = kept
        elif blocks:
            noop.add(pno)
    return out, noop


# ---------------------------------------------------------------- 不送 AI（0030）
def skipped_pages_of(grade: HomeworkGrade) -> list[int]:
    """整页跳过的页号，**永远返回排好序的 int 列表**。

    存的是 JSON 文本，坏数据/空值一律当「一页都不跳」—— 这个字段读错的后果是
    「以为跳过了一页、其实批了」，或者更糟「以为批了、其实跳了」，两种都别猜。
    """
    raw = _json_list(grade.skipped_pages)
    out = []
    for v in raw:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n >= 1:
            out.append(n)
    return sorted(set(out))


def set_page_skips(db: Session, gid: int, pages) -> dict:
    """整页不送 AI：**整份替换**（与框一样，"屏幕上的样子"才是真值）。

    为什么不按页增删：老师说的是「这几页别看」，前端手上就有完整集合，
    发一次替换不会出现「删了第 2 页、第 5 页却被旧值带回来」。
    ⚠️ 只存页号，**不动框** —— 取消跳过后框还在，不用重画。
    """
    grade = get_grade(db, gid)
    if grade.status == "running":
        raise GradeError(409, "正在批改，等这一遍跑完再改「不送 AI」的页")
    total = max(1, int(grade.total or 1))
    clean: list[int] = []
    for v in pages or []:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n < 1 or n > total:
            raise GradeError(422, f"第 {n} 页不存在 —— 这份作业只有 {total} 页")
        clean.append(n)
    grade.skipped_pages = json.dumps(sorted(set(clean)))
    db.commit()
    return {"skipped_pages": skipped_pages_of(grade)}


def region_preview_png(db: Session, gid: int, spec: str, zoom: float = 1.6) -> bytes:
    """把「一块（可跨页多段）」现裁成 PNG **直接返回、不落盘**。

    这是「分割截图完后看不到图」那一问的正解：老师画完线、框完题，右栏每一行
    都能立刻看到这块到底切成了什么，**保存前就能看**（所以走 spec 而不是 rid）。
    与录题页 `/documents/{id}/region-image` 同一套做法与同一套理由：

      · 不落盘 —— `data/uploads/crops/` 里的每张图都有数据库行引用它，
        靠引用计数回收。预览图没有行引用，攒多了就是纯垃圾（实测踩过：
        题库 0 行、盘上 92 张图）。
      · GET + 查询串 —— 要能直接当 `<img src>` 用，浏览器才会替我们做缓存、
        懒加载与并发控制。

    `spec` 形如 `1:40,540,1000,800`，跨页用 `;` 连接
    （与 documents 那个接口的语法一致，量纲同为 0~1000）。
    """
    import io

    from PIL import Image

    segs = []
    for part in str(spec or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise GradeError(422, f"区域写法不对：{part}（应为 页号:x0,y0,x1,y1）")
        head, tail = part.split(":", 1)
        try:
            pno = int(head)
            nums = [float(x) for x in tail.split(",")]
        except ValueError as e:
            raise GradeError(422, f"区域写法不对：{part}") from e
        box = _region_box(nums)
        if box is None:
            raise GradeError(422, f"这一块太小或位置不对：{part}")
        segs.append((pno, box))
    if not segs:
        raise GradeError(422, "没有给出要预览的区域")

    tiles = []
    for pno, box in segs:
        try:
            png = page_png(db, gid, pno)
        except GradeError:
            raise
        with Image.open(png) as im:
            im = im.convert("RGB")
            w, h = im.size
            px0 = int(w * box[0] / 1000.0)
            py0 = int(h * box[1] / 1000.0)
            px1 = max(px0 + 2, min(w, int(w * box[2] / 1000.0)))
            py1 = max(py0 + 2, min(h, int(h * box[3] / 1000.0)))
            tile = im.crop((px0, py0, px1, py1)).copy()
        # 预览图不看细节，只让老师确认「切的是不是这一块」——
        # 按 zoom 放大到长边 ≈ 900 就够，太大反而让右栏一排卡片拉不动。
        tiles.append(tile)

    canvas = tiles[0] if len(tiles) == 1 else _stack_images(tiles)
    if canvas is None:
        raise GradeError(422, "这块裁不出内容")
    edge = max(canvas.size)
    scale = float(zoom) * 900.0 / float(edge or 1)
    if abs(scale - 1.0) > 0.06:
        w, h = canvas.size
        canvas = canvas.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    canvas.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _region_box(values) -> list[int] | None:
    """校验并规整成一个框。**位置反了自动纠正，太小就判无效**。

    太小不是「凑合能用」而是真的不能用：0~1000 制下 20 ≈ 纸面 2%，
    比这更小的框裁出来只是一团糊字，送模型等于花钱买一句「读不清」。
    """
    try:
        v = [int(round(float(x))) for x in (values or [])]
    except (TypeError, ValueError):
        return None
    if len(v) != 4:
        return None
    x0, x1 = sorted((max(0, min(1000, v[0])), max(0, min(1000, v[2]))))
    y0, y1 = sorted((max(0, min(1000, v[1])), max(0, min(1000, v[3]))))
    if (x1 - x0) < REGION_MIN_SIDE or (y1 - y0) < REGION_MIN_SIDE:
        return None
    return [x0, y0, x1, y1]


def put_regions(db: Session, gid: int, payload: GradeRegionsPut) -> list[dict]:
    """**整份替换**老师画的框（段）。

    为什么不是逐条增删、也不是按页替换：跨页题的两段天然落在不同页上，
    按页提交的话，「一题两段」这个组合没有任何一个时刻能被原子地写进去。
    整份替换的结果永远等于老师屏幕上看到的样子，不会出现「界面 5 段、库里 7 条」。

    段的顺序（`seg`）由**后端按几何重排**：先页、再上边。前端只负责说
    「这几段是同一题」（同一个 `seq`），不用维护拼接顺序。
    """
    grade = get_grade(db, gid)
    if grade.status == "running":
        raise GradeError(409, "正在批改，等这一遍跑完再改框 —— 否则这一批用的框是哪一版说不清")

    rows = list(payload.regions or [])
    pages = max(1, int(grade.total or 1))
    limit = MAX_REGIONS_PER_PAGE * pages
    if len(rows) > limit:
        raise GradeError(422, f"这份作业最多画 {limit} 个框（每页 {MAX_REGIONS_PER_PAGE} 个）")

    # ⚠️ 分组意愿必须由调用方**显式**给（`grouped`），不靠猜：
    #    「所有 seq 都是 0」既可能是「一题两段」，也可能是「老调用方的 8 个独立框」，
    #    猜错的方向是把 8 道题并成一道，比多传一个布尔字段糟得多。
    seqs = [int(r.seq or 0) for r in rows]
    if not payload.grouped:
        seqs = list(range(len(rows)))

    keep: list[dict] = []
    for i, reg in enumerate(rows):
        page_no = int(reg.page_no or 1)
        if page_no < 1 or page_no > pages:
            raise GradeError(422, f"第 {i + 1} 个框画在第 {page_no} 页上，但这份作业只有 {pages} 页")
        box = _region_box(reg.box)
        if box is None:
            raise GradeError(
                422,
                f"第 {i + 1} 个框太小或位置不对 —— 要能框住一整道题"
                f"（宽高都不能小于纸面的 {REGION_MIN_SIDE / 10:.0f}%）",
            )
        keep.append({
            "page_no": page_no,
            "seq": seqs[i],
            "q_no": str(reg.q_no or "").strip()[:16],
            "box": box,
            "skipped": bool(getattr(reg, "skipped", False)),
        })

    # 同一题内的拼接顺序：几何位置说了算，前端给的 seg 只当没有返回值时的兜底
    by_seq: dict[int, list[dict]] = {}
    for row in keep:
        by_seq.setdefault(row["seq"], []).append(row)
    for segs in by_seq.values():
        segs.sort(key=_seg_key)
        for i, row in enumerate(segs):
            row["seg"] = i
        # 「不送 AI」按**整块**算：跨页题只跳过上半段没有意义 —— 只批半道题比不批更糟。
        # 所以只要有一段标了跳过，这一题的每一段都当跳过（库里也写成一致的值，
        # 免得下次读出来是一半一半）。
        if any(r["skipped"] for r in segs):
            for r in segs:
                r["skipped"] = True

    db.execute(delete(HomeworkGradeRegion).where(HomeworkGradeRegion.grade_id == grade.id))
    for row in sorted(keep, key=lambda x: (x["seq"], x["seg"])):
        db.add(HomeworkGradeRegion(
            owner_id=config.OWNER_ID,
            grade_id=grade.id,
            page_no=row["page_no"],
            seq=row["seq"],
            seg=row["seg"],
            q_no=row["q_no"],
            box=json.dumps(row["box"]),
            skipped=int(bool(row.get("skipped"))),
            created_at=_now(),
        ))
    db.commit()
    return list_regions(db, grade.id)


def copy_regions(db: Session, gid: int, from_gid: int) -> list[dict]:
    """把**同一节课另一份**的框照抄过来（一套卷只画一次）。

    ⚠️ 拷的是坐标本身，不是「模板」。不同学生拍照会有平移/旋转，框会偏 ——
    所以界面必须提示「宁大勿小」，且 `_crop_region` 会按 `REGION_PAD` 外扩兜一层。
    跨课时不拷：不同卷子的排版不一样，拷过去只会把框画在错误的题上。
    """
    grade = get_grade(db, gid)
    if grade.status == "running":
        raise GradeError(409, "正在批改，等这一遍跑完再改框")
    if int(from_gid) == grade.id:
        raise GradeError(422, "不能从自己这一份抄框")
    src = get_grade(db, from_gid)
    if int(src.lesson_id) != int(grade.lesson_id):
        raise GradeError(422, "只能沿用同一节课里的框 —— 不同卷子的排版不一样")
    src_rows = _regions_of(db, src.id)
    if not src_rows:
        raise GradeError(422, "那一份还没有画框，没有可沿用的")

    db.execute(delete(HomeworkGradeRegion).where(HomeworkGradeRegion.grade_id == grade.id))
    for r in src_rows:
        db.add(HomeworkGradeRegion(
            owner_id=config.OWNER_ID,
            grade_id=grade.id,
            page_no=int(r.page_no or 1),
            seq=int(r.seq or 0),
            seg=int(r.seg or 0),
            q_no=r.q_no or "",
            box=r.box or "[]",
            skipped=int(r.skipped or 0),
            created_at=_now(),
        ))
    db.commit()
    return list_regions(db, grade.id)


def _crop_region(png_path: str, box, out_dir: Path, seq: int) -> Path | None:
    """按 0~1000 的框从页图上裁一块，外扩 `REGION_PAD`，放大后落盘。

    返回新文件路径；框不可用 / 图读不出来时返回 **None**（不抛）：
    一个框坏了不该毁掉一整页的批改结果。
    """
    from PIL import Image      # 与 grade_export 同一条依赖，不引新库

    b = _region_box(box)
    if b is None:
        return None
    try:
        # 与 grade_ai 的送模型分辨率对齐。延迟 import：grade_ai 缺席时整条链路
        # 应该走「AI 模块没就位」的既有分支，而不是在这里 ImportError。
        try:
            from .grade_ai import GRADE_MAX_EDGE
        except Exception:                        # noqa: BLE001
            GRADE_MAX_EDGE = 2200
        with Image.open(png_path) as im:
            im = im.convert("RGB")
            w, h = im.size
            if w < 8 or h < 8:
                return None
            x0 = max(0, b[0] - REGION_PAD)
            y0 = max(0, b[1] - REGION_PAD)
            x1 = min(1000, b[2] + REGION_PAD)
            y1 = min(1000, b[3] + REGION_PAD)
            px0 = int(w * x0 / 1000.0)
            px1 = int(w * x1 / 1000.0)
            py0 = int(h * y0 / 1000.0)
            py1 = int(h * y1 / 1000.0)
            # 至少 2px：极小框在极端比例下会算出 0 宽，crop 会抛
            px1 = max(px0 + 2, min(w, px1))
            py1 = max(py0 + 2, min(h, py1))
            px0 = min(px0, px1 - 2)
            py0 = min(py0, py1 - 2)
            tile = im.crop((px0, py0, px1, py1))
            zoom = min(REGION_MAX_ZOOM,
                       max(1.0, float(GRADE_MAX_EDGE) / float(max(tile.size))))
            if zoom > 1.01:
                tile = tile.resize(
                    (max(1, int(tile.width * zoom)), max(1, int(tile.height * zoom))),
                    Image.LANCZOS,
                )
            out_dir.mkdir(parents=True, exist_ok=True)
            out = out_dir / f"region_{int(seq):03d}.png"
            tile.save(out, "PNG")
            return out
    except Exception:                            # noqa: BLE001
        return None


def _stack_images(tiles: list, gap: int = REGION_GAP):
    """把几张 Pillow 图竖着拼成一张（宽度取最宽，白底填充）。

    只在「跨文件 / 照片」这条兜底路径上用。PDF 的多段拼接走
    `pdf_adapter.crop_regions` —— 那边是渲染级拼接，比贴图更干净。
    """
    from PIL import Image

    if not tiles:
        return None
    w = max(t.width for t in tiles)
    h = sum(t.height for t in tiles) + gap * (len(tiles) - 1)
    canvas = Image.new("RGB", (max(1, w), max(1, h)), (255, 255, 255))
    y = 0
    for t in tiles:
        canvas.paste(t, (0, y))
        y += t.height + gap
    return canvas


def _fit_to_edge(path: Path) -> Path:
    """把已落盘的一张图缩放到长边 ≈ `GRADE_MAX_EDGE`（与 `_crop_region` 同一把尺子）。

    为什么跨页拼图也要过这一道：单段走 `_crop_region` 会把图放大到 2200px，
    而 `crop_regions` 只是按 zoom 渲染、不放大。不过这一道的话，
    **跨页题反而比单页题糊** —— 它内容更多、本来更需要分辨率。
    放大上限与单段一致（`REGION_MAX_ZOOM`）：再大只是把噪声一起放大。
    """
    from PIL import Image

    try:
        from .grade_ai import GRADE_MAX_EDGE
    except Exception:                            # noqa: BLE001
        GRADE_MAX_EDGE = 2200
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            edge = max(w, h)
            if edge <= 0:
                return path
            scale = float(GRADE_MAX_EDGE) / float(edge)
            if scale > 1.0:
                scale = min(scale, REGION_MAX_ZOOM)
            if abs(scale - 1.0) < 0.02:
                return path
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                           Image.LANCZOS)
            im.save(path, "PNG")
        return path
    except Exception:                            # noqa: BLE001
        return path                              # 缩放失败就用原图，别因此判整块失败


def _crop_block(block: dict, slots_by_pno: dict, out_dir: Path) -> Path | None:
    """裁一个**块**（一道题，可含多段）成一张图。返回落盘路径，失败返回 None。

    三条路径，按「能不能少造轮子」排：

      1. **单段** → `_crop_region`（Pillow 从页图裁）。页图本来就是缓存的，
         不需要把 0~1000 换算成 PDF 点。
      2. **多段且都在同一个 PDF 上** → 复用 `pdf_adapter.crop_regions`。
         它本来就是「多个区域（可跨页）竖着拼成一张 PNG」，批量录题的
         跨页题原貌图走的就是它。这里只负责把归一化框换成点坐标。
      3. **多段但跨文件 / 是照片** → 逐段 Pillow 裁再竖拼。
         照片一页一张，理论上不会跨页；这条是兜底，保证不崩而不是主路径。

    ⚠️ 与 `_crop_region` 一样：坏一个块不该毁一整页，所以**全部失败返回 None**，
    由调用方补一条 ungradable 占位题。
    """
    segs = block.get("segments") or []
    if not segs:
        return None
    seq = int(block.get("seq") or 0)

    slots: list[dict] = []
    for s in segs:
        slot = slots_by_pno.get(int(s.get("page_no") or 1))
        if slot is None or slot.get("path") is None:
            return None
        slots.append(slot)

    if len(segs) == 1:
        try:
            png = pdf_adapter.render_page(
                str(slots[0]["path"]), int(slots[0]["local"]), str(slots[0]["cache_dir"]))
        except Exception:                        # noqa: BLE001
            return None
        return _crop_region(png, segs[0].get("box"), out_dir, seq)

    src = str(slots[0]["path"])
    same_src = len({str(s["path"]) for s in slots}) == 1
    if same_src and src.lower().endswith(".pdf"):
        regions = []
        try:
            for seg, slot in zip(segs, slots):
                W, H = pdf_adapter.page_size(src, int(slot["local"]))
                b = _region_box(seg.get("box"))
                if b is None or W <= 0 or H <= 0:
                    return None
                pad_x = W * REGION_PAD / 1000.0
                pad_y = H * REGION_PAD / 1000.0
                regions.append((
                    int(slot["local"]),
                    max(0.0, b[0] / 1000.0 * W - pad_x),
                    max(0.0, b[1] / 1000.0 * H - pad_y),
                    min(W, b[2] / 1000.0 * W + pad_x),
                    min(H, b[3] / 1000.0 * H + pad_y),
                ))
            out_dir.mkdir(parents=True, exist_ok=True)
            name = pdf_adapter.crop_regions(
                src, regions, str(out_dir), zoom=REGION_PDF_ZOOM, gap=REGION_GAP)
            return _fit_to_edge(out_dir / name)
        except Exception:                        # noqa: BLE001
            return None

    from PIL import Image

    tiles = []
    try:
        for seg, slot in zip(segs, slots):
            png = pdf_adapter.render_page(
                str(slot["path"]), int(slot["local"]), str(slot["cache_dir"]))
            b = _region_box(seg.get("box"))
            if b is None:
                return None
            with Image.open(png) as im:
                im = im.convert("RGB")
                w, h = im.size
                x0 = max(0, b[0] - REGION_PAD)
                y0 = max(0, b[1] - REGION_PAD)
                x1 = min(1000, b[2] + REGION_PAD)
                y1 = min(1000, b[3] + REGION_PAD)
                px0, py0 = int(w * x0 / 1000.0), int(h * y0 / 1000.0)
                px1, py1 = int(w * x1 / 1000.0), int(h * y1 / 1000.0)
                px1 = max(px0 + 2, min(w, px1))
                py1 = max(py0 + 2, min(h, py1))
                px0 = min(px0, px1 - 2)
                py0 = min(py0, py1 - 2)
                tiles.append(im.crop((px0, py0, px1, py1)).copy())
        canvas = _stack_images(tiles)
        if canvas is None:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"region_{seq:03d}.png"
        canvas.save(out, "PNG")
        return _fit_to_edge(out)
    except Exception:                            # noqa: BLE001
        return None


def _region_placeholder(block: dict, reason: str) -> dict:
    """框里什么都没批出来时的**占位题**。

    必须留一条，否则老师只看到「这页比预期少一题」，会以为是自己漏画了框。
    verdict 给 ungradable（不是 wrong）：没读到 ≠ 学生没写。

    参数是**块**（一道题，可能多段）。`region_box` 保留第一段，是为了不破坏
    已经按它断言的老测试；多段的完整列表放在 `region_boxes`。
    """
    boxes = [s.get("box") for s in (block.get("segments") or [])] or [[]]
    return {
        "q_no": str(block.get("q_no") or ""),
        "qtype": None,
        "stem": "",
        "student_answer": "",
        "correct_answer": "",
        "verdict": "ungradable",
        "basis": reason,
        "confidence": "low",
        "kp_name": "",
        "error_reason": "",
        "figure_note": "",
        "flags": ["region_empty"],
        "raw": {
            "question": {
                "region_box": boxes[0],
                "region_boxes": boxes,
                "region_seq": block.get("seq"),
            },
            "meta": {"model": "", "finish_reason": "", "mode": "", "sample": 1},
        },
    }


# ---------------------------------------------------------------- 页 ↔ 文件
def _page_slots(db: Session, grade: HomeworkGrade) -> list[dict]:
    """把「整份作业的第 N 页」摊平成一张表：第 N 页在哪个文件的第几页。

    为什么要摊平：一次交两张照片 = 两个文件、两页，但前端只认 1..total 的页号。
    页号按文件 id 的顺序连排（与详情里 files 的顺序一致），这样老师看到的
    「第 2 页」和列表里的第二个文件是对得上的。
    """
    rows = db.scalars(
        select(HomeworkGradeFile)
        .where(HomeworkGradeFile.grade_id == grade.id, HomeworkGradeFile.role == "submission")
        .order_by(HomeworkGradeFile.id)
    ).all()
    out: list[dict] = []
    pno = 0
    for f in rows:
        path: Path | None = None
        if f.lesson_file_id:
            lf = db.get(LessonFile, f.lesson_file_id)
            if lf is not None:
                path = storage.safe_join(lf.stored)      # lesson_files.stored 是相对 UPLOAD_DIR
        elif (f.stored or "").strip():
            path = storage.safe_join(f.stored)
        n = max(1, int(f.pages or 1))
        cache = _page_cache_dir(grade.id, f.id)
        for i in range(n):
            pno += 1
            out.append({"pno": pno, "local": i + 1, "path": path,
                        "file_id": f.id, "cache_dir": cache})
    return out


# ---------------------------------------------------------------- 上下文
def _answer_texts(db: Session, grade: HomeworkGrade,
                  respect_mode: bool = True) -> tuple[str, str]:
    """凑出"老师给的答案"与"评分细则"两段文字，喂给 AI 层。

    两处来源拼在一起：粘贴的文字（建任务时落成的 txt）与引用的 lesson_files
    （上传时就抽好文字了）。**没勾条件时给空串**：老师没给依据，就不该往 ctx 里塞东西。
    勾了哪个给哪个，两个都勾就两段都给（答案定对错、细则定 partial 与漏步）。

    respect_mode=False 只给界面的回显用：老师切到「AI 自己解」之后，
    之前填过的答案还得在文本框里，不然切一下就没了。
    """
    # 过滤放在末尾统一做（见函数尾那段 `if respect_mode:`）—— 这里不再提前 return，
    # 否则「勾了 key 没勾 rubric」这种半开状态要写两处口径，早晚对不上。
    parts: dict[str, list[str]] = {"answer": [], "rubric": []}
    rows = db.scalars(
        select(HomeworkGradeFile)
        .where(HomeworkGradeFile.grade_id == grade.id,
               HomeworkGradeFile.role.in_(("answer", "rubric")))
        .order_by(HomeworkGradeFile.id)
    ).all()
    for f in rows:
        text = ""
        # 0034 起，上传的依据文件自带一份正文（PDF/Word/Excel 都抽好了）——
        # **优先用它**：原件是 PDF 时 `stored` 根本不能当文本念。
        if (f.text or "").strip():
            text = f.text
        elif (f.stored or "").strip():
            p = storage.safe_join(f.stored)
            if p is not None and p.exists():
                try:
                    text = p.read_bytes().decode("utf-8-sig")
                except (OSError, UnicodeDecodeError):
                    text = ""
        elif f.lesson_file_id:
            lf = db.get(LessonFile, f.lesson_file_id)
            text = (lf.text if lf is not None else "") or ""
        if text.strip():
            parts[f.role].append(text.strip())
    key_text = "\n\n".join(parts["answer"])
    rub_text = "\n\n".join(parts["rubric"])
    if respect_mode:
        # **勾了哪个才给哪个**（逐段过滤，不是「有条件就全给」）：
        #   · 一个条件都没勾 → 两段都空（老师没给依据，不该往 ctx 里塞东西）；
        #   · 只勾 key → 细则那段就算以前传过也不给 —— 否则老师收回了条件、
        #     提示词里却还在按旧的细则要求，界面和实际判定对不上；
        #   · 两个都勾 → 两段都给（答案定对错、细则定 partial 与漏步）。
        _m = grade_basis.modes_of(grade)
        if "key" not in _m:
            key_text = ""
        if "rubric" not in _m:
            rub_text = ""
    return key_text, rub_text


def _answer_images(db: Session, grade: HomeworkGrade) -> dict[str, list[str]]:
    """「老师给的答案 / 评分细则」里的**图片**，按 role 分组返回磁盘路径。

    为什么需要这条路：老师手上常常只有一张**答案照片**（参考答案页拍一张、
    或者自己手写的细则拍一张）。以前只读抽取出来的文字，照片抽不出字 →
    判据为空 → `create_grade` 干脆把这种文件拦在门外（422，让你去粘贴文字）。
    现在把图**真的送进模型**，那条硬拦才不再需要。

    规则：**已经有文字的文件不再送图**。同一份 PDF 答案既有文字层又要送图，
    等于把 token 花两遍，而文字比图更省、更准。
    一个条件都没勾 → 返回空（老师没给依据，不该往 ctx 里塞东西）。
    """
    out: dict[str, list[str]] = {"answer": [], "rubric": []}
    if not grade_basis.modes_of(grade):
        return out
    rows = db.scalars(
        select(HomeworkGradeFile)
        .where(HomeworkGradeFile.grade_id == grade.id,
               HomeworkGradeFile.role.in_(("answer", "rubric")))
        .order_by(HomeworkGradeFile.id)
    ).all()
    for f in rows:
        role = f.role if f.role in out else "answer"
        # 0034：自落盘的依据文件把正文存在 text 列里（原件可能是 PDF/Excel）。
        text: str = f.text or ""
        path: Path | None = None
        if f.lesson_file_id:
            lf = db.get(LessonFile, f.lesson_file_id)
            if lf is not None:
                text = text or (lf.text or "")
                path = storage.safe_join(lf.stored)
        elif (f.stored or "").strip():
            path = storage.safe_join(f.stored)
            if not text and path is not None and path.exists() \
                    and path.suffix.lower() == ".txt":
                try:
                    text = path.read_bytes().decode("utf-8-sig")
                except (OSError, UnicodeDecodeError):
                    text = ""
        if (text or "").strip():
            continue
        if path is not None and path.exists() and path.suffix.lower() in _IMAGE_EXTS:
            out[role].append(str(path))
    return out


def _ctx_base(db: Session, grade: HomeworkGrade) -> dict:
    stu = db.get(Student, grade.student_id)
    key_text, rubric_text = _answer_texts(db, grade)
    imgs = _answer_images(db, grade)
    return {
        "student": (stu.name if stu is not None else "") or "",
        "answer_mode": grade.answer_mode,
        "basis_modes": _modes_list(grade),
        "answer_text": key_text,
        "rubric_text": rubric_text,
        # 答案/细则的**图片**（老师拍的照片）。没有文字依据时才非空，
        # 由 grade_ai 作为额外图一起送进模型。
        "answer_images": imgs["answer"],
        "rubric_images": imgs["rubric"],
    }


# ---------------------------------------------------------------- 调 AI（唯一接口）
def _ai_ready() -> tuple[bool, str]:
    """`services/grade_ai.py` 在并行开发，可能还不存在。

    所以这里**延迟 import + 认错**：缺文件时整份落 failed 并把原因说清楚，
    而不是让每个请求 500（那会让整个批改路由看起来"坏了"，其实只是另一个文件没到）。
    """
    try:
        from . import grade_ai  # noqa: F401
    except ImportError as e:
        return False, f"AI 批改模块还没就位（services/grade_ai.py 缺失：{e}）"
    return True, ""


def _recognize_page(png: str, ctx: dict) -> tuple[list[dict], str]:
    """调一次识别。返回 (items, err) —— 两者互斥，err 非空就是"这页没批成"。"""
    ready, why = _ai_ready()
    if not ready:
        return [], why
    from .grade_ai import recognize_page
    try:
        items, err = recognize_page(png, ctx)
    except Exception as e:                           # noqa: BLE001
        # 契约说它永不抛。这里仍然接住：并行开发期真抛了，最多这一页算失败，
        # 不该让整个线程带着 half-written 状态死掉。
        return [], f"AI 层异常（{type(e).__name__}: {e}）"
    if err:
        return [], str(err)
    if not isinstance(items, list):
        return [], "AI 层返回的不是逐题列表"
    return items, ""


def _recognize_region(png: str, ctx: dict) -> tuple[list[dict], str]:
    """调一次「单题区域」识别。契约与 `_recognize_page` 完全一致（两者互斥）。"""
    ready, why = _ai_ready()
    if not ready:
        return [], why
    from .grade_ai import recognize_region
    try:
        items, err = recognize_region(png, ctx)
    except Exception as e:                           # noqa: BLE001
        return [], f"AI 层异常（{type(e).__name__}: {e}）"
    if err:
        return [], str(err)
    if not isinstance(items, list):
        return [], "AI 层返回的不是逐题列表"
    return items, ""


# ---------------------------------------------------------------- 逐页写入
def _item_row(r: dict, gid: int, pno: int, seq: int, run_no: int = 0) -> HomeworkGradeItem:
    raw = r.get("raw")
    if isinstance(raw, str):
        raw_txt = raw
    else:
        raw_txt = json.dumps(raw if raw is not None else r, ensure_ascii=False, default=str)
    flags = [str(x) for x in (r.get("flags") or []) if str(x).strip()]
    return HomeworkGradeItem(
        id=uuid.uuid4().hex[:12],
        owner_id=config.OWNER_ID,
        grade_id=gid,
        seq=seq,
        page_no=pno,
        q_no=str(r.get("q_no") or "").strip(),
        qtype=_qtype(r.get("qtype")),
        stem=str(r.get("stem") or ""),
        student_answer=str(r.get("student_answer") or ""),
        correct_answer=str(r.get("correct_answer") or ""),
        verdict=_verdict(r.get("verdict")),
        score=_num(r.get("score")),               # 没判就是 NULL，不给 0
        full_score=_num(r.get("full_score")),
        basis=str(r.get("basis") or ""),
        figure_note=str(r.get("figure_note") or ""),
        confidence=_confidence(r.get("confidence")),
        kp_name=str(r.get("kp_name") or "").strip(),
        tags=json.dumps(knowledge.clean_tags(r.get("tags")), ensure_ascii=False),
        error_reason=str(r.get("error_reason") or ""),
        # 两个结构信号（0030）。**不认识的值一律归空**，不猜 —— 猜成 question 会让
        # 「这块像页脚」的提示消失，猜成 header 又会诱导老师跳过一道真题。
        block_kind=_block_kind(r.get("block_kind")),
        tail_note=str(r.get("tail_note") or "").strip()[:200],
        # 分类标签（0031）。只收「键值都是短字符串」的那些 —— 模型偶尔把一整段
        # 解释塞进来，那会在题卡上变成一个大得离谱的标签。
        labels=json.dumps(_labels_of(r.get("labels")), ensure_ascii=False),
        flags=json.dumps(flags, ensure_ascii=False),
        raw=raw_txt,
        transcription_version=1,
        status="pending",                          # AI 初稿，等老师看
        run_no=run_no,                             # 属于第几轮重批（0038）
        created_at=_now(),
    )


def _write_page_items(gid: int, pno: int, items: list[dict], curriculum_id: int | None,
                      run_no: int) -> None:
    """把一页的结果落库。**只在批改主线程里调**（SQLite 单写者，写必须串行）。"""
    db = SessionLocal()
    try:
        # 同一轮里这一页若被写过两次（重试），清掉本轮这一页的旧行 —— 不清会留成两行，
        # seq 重排后就并排显示两遍。**只清本轮**：上一代那一页的题是老师正在看的，动不得。
        db.execute(delete(HomeworkGradeItem).where(
            HomeworkGradeItem.grade_id == gid, HomeworkGradeItem.page_no == pno,
            HomeworkGradeItem.run_no == run_no))
        for idx, r in enumerate(items):
            it = _item_row(r, gid, pno, pno * 1000 + idx, run_no)
            # 考点尽力挂到知识树上 —— 挂不上不是错误（多数体系根本没有知识树），
            # 只是掌握度那边会少一根线。与 batch_page 同一套处理。
            if it.kp_name:
                names, node_id, _cur = knowledge.resolve_kp(
                    db, [it.kp_name], curriculum_id, fuzzy=True)
                if names:
                    it.kp_name = names[0]
                it.node_id = node_id
            db.add(it)
        db.commit()
    finally:
        db.close()


def _renumber(gid: int) -> None:
    """seq 收口成 1..N（按「页号 → 页内顺序」）。页是并行回来的，完成顺序不等于卷面顺序。

    **只排显示中的那一代**：重批没成功时库里还躺着这一轮的半截题行，一起排会把它们的
    seq 也算进 1..N，等下次换代时旧行早被删了 —— 但更糟的是「排完发现 N 变大了」这种
    只在特定失败顺序下才出现的怪现象。可见代由 `grade.item_run` 定，与 detail() 同一口径。
    """
    db = SessionLocal()
    try:
        g = db.get(HomeworkGrade, gid)
        if g is None:
            return
        rows = db.scalars(
            select(HomeworkGradeItem)
            .where(HomeworkGradeItem.grade_id == gid,
                   HomeworkGradeItem.run_no == int(g.item_run or 0))
            .order_by(HomeworkGradeItem.page_no, HomeworkGradeItem.seq, HomeworkGradeItem.id)
        ).all()
        for i, it in enumerate(rows, start=1):
            it.seq = i
        db.commit()
    finally:
        db.close()


def _settle_run(db: Session, g: HomeworkGrade, run_no: int, keep: bool) -> None:
    """把「这一轮」（run_no）跟「显示中的那一代」（g.item_run）结账 —— 唯一决定留谁的地方。

    keep=True （新一轮全成）：指针换到这一轮，其它代的题行全删。挂在旧题上的标注随
                外键 `ON DELETE CASCADE` 一起走（`db.py` 每个连接都开了
                 `PRAGMA foreign_keys=ON`）；页级标注 `item_id` 为空，不在这次删除里，
                那是老师画在纸上的话，与哪一轮 AI 结果无关。
    keep=False（没全成 / 被终止）：删掉这一轮写进去的题行，**指针不动** —— 老师上一次
                看到的逐题判读、逐题复核状态、批注一个字都不变。这正是本次要修的东西：
                以前的实现一进门就删，AI 一失败就再也拿不回来。

    ⚠️ 例外：**根本没有上一代**（第一次批改就失败/终止）时不能把结果丢掉 ——
       那时把这一轮直接当显示中的那一代，与改动前完全一致（批到几页就能看几页、能复核）。
       判据是「有没有属于 item_run 的题行」，不是「item_run 是不是 0」：迁移来的老数据
       item_run=0 且有题行，那是真的上一代。
    """
    old = int(g.item_run or 0)
    has_old = bool(db.scalar(
        select(func.count()).select_from(HomeworkGradeItem).where(
            HomeworkGradeItem.grade_id == g.id, HomeworkGradeItem.run_no == old)
    ) or 0)
    if keep or not has_old:
        if keep and old != run_no:
            db.execute(delete(HomeworkGradeItem).where(
                HomeworkGradeItem.grade_id == g.id, HomeworkGradeItem.run_no != run_no))
        g.item_run = run_no
        if keep:
            # 新一代是**没人复核过**的 AI 初稿：上一次那个「整份已确认」必须作废，
            # 否则统计口径会读到一份没人看过就被标成已确认的结果。
            # 只在成功换代时清 —— 失败时旧结果还在，那份确认也还有效（见 launch 的注释）。
            g.reviewed_at = None
    else:
        db.execute(delete(HomeworkGradeItem).where(
            HomeworkGradeItem.grade_id == g.id, HomeworkGradeItem.run_no == run_no))


def _bump(gid: int, done: int, failed: int) -> None:
    db = SessionLocal()
    try:
        g = db.get(HomeworkGrade, gid)
        if g is not None:
            g.done, g.failed = done, failed
            db.commit()
    finally:
        db.close()


def _finalize(gid: int, done: int, first_err: str = "", abort: str = "",
              canceled: bool = False, run_no: int = 0) -> None:
    """收尾。状态机与 `batch_page._finalize` 同一套（前端不用分叉）：

    全成 → reviewing（**不是 done**：等人看）；全失败 → failed；一半 → partial。
    `failed` 在这里按 `total - done` 补算：线程中途挂了的话，没轮到的页也要算没批成，
    否则前端会看到一个永远停在「3/5」的进度条。

    ⚠️ **终止（canceled）不算失败**。老师点终止多半是因为「太慢了」，已批的那些页
    是他要的结果 —— 所以批到几页就留几页，状态给 `reviewing` 让他照常复核，
    只在 error 里写清「只批了 N/M 页」。把它标成 failed 的话，那些结果在列表里
    会显示成失败、还要重新批一遍，等于白等。

    `run_no` 是这一轮写进的是哪一代（0038）。>0 时在这里结账：全成才换代、否则把
    这一轮丢掉。默认 0 = 不结账（历史调用方 / 单测直接调它时没有"轮"的概念）。
    """
    db = SessionLocal()
    try:
        g = db.get(HomeworkGrade, gid)
        if g is None:
            return
        failed = max(0, int(g.total or 0) - done)
        g.done, g.failed = done, failed
        g.finished_at = _now()
        # ★ 换代结账**先于**写状态：这个 session 里一次 commit，不会出现
        #   「状态已经是 reviewing、界面上还是上一代」的中间态。
        if run_no > 0:
            _settle_run(db, g, run_no, keep=(not canceled) and done > 0 and failed == 0)
        if canceled:
            g.status = "reviewing" if done > 0 else "failed"
            g.error = (f"已手动终止：只批了 {done}/{int(g.total or 0)} 页"
                       + (f"（{first_err}）" if first_err else "")
                       + ("，已批的可以照常复核" if done > 0 else "，一页都没批完"))
        elif done == 0:
            g.status = "failed"
            g.error = abort or f"整份都没批成：{first_err or 'AI 没有返回结果'}"
        elif failed == 0:
            g.status = "reviewing"
            g.error = ""
        else:
            g.status = "partial"
            g.error = (abort or f"{failed} 页没批成") + (f"（{first_err}）" if first_err else "")
        g.error = (g.error or "")[:500]
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------- 线程
_run_lock = threading.Lock()
_running: set[int] = set()
"""老师点了「终止」的 gid。

⚠️ 为什么不在数据库里存一个 `cancel_requested` 字段：
   写库要开 Session，而这里是从**请求线程**写、**批改线程**读；进程崩了还会留下
   一个永远为真的僵尸标记，下次开批立刻自我终止。进程内的集合就没这个问题 ——
   进程一崩它自动消失，语义正好是「这次运行被要求停」。

⚠️ 为什么不用 threading.Event：每个 gid 一个 Event 得配一张 dict 还要清理，
   而这里只需要「有没有被要求停」这一个布尔，集合的 add/discard 就够了。
"""
_cancel: set[int] = set()


def is_canceled(gid: int) -> bool:
    with _run_lock:
        return gid in _cancel


def request_cancel(gid: int) -> bool:
    """请求终止。**只在本进程真的在跑这一份时才受理**（返回 True）。

    没在跑却返回成功，前端会一直等一个永远不会来的状态变化 —— 那正是
    「点了没反应」的经典来源。所以这里必须区分「受理了」和「没在跑」。
    """
    with _run_lock:
        if gid not in _running:
            return False
        _cancel.add(gid)
        return True


def _human_work_on(db: Session, grade: HomeworkGrade) -> str:
    """这份批改上还有没有「老师亲手做过、重批会覆盖掉」的东西。返回人话，空串 = 没有。

    为什么判据是这四条而不是「批过没有」：重批**失败时旧结果会保留**（0038 的换代口径），
    所以「批过一次」本身不该拦人 —— 老师对 AI 草稿不满意、想重跑，那是正常流程。
    真正会被（成功后的）换代清掉的是**老师的劳动**：

      · status=done / reviewed_at → 整份已经确认过；
      · 有 reviewed_at 的题           → 逐题复核过（改判、写错因、挂知识点）；
      · created_by=teacher 的标注     → 在原件上画过批注。

    只统计**当前显示那一代**的题：上一代之外的残留世代本来就不在界面上，
    为它弹一次「你复核过 N 道题」会让老师莫名其妙。
    """
    if grade.status == "done" or grade.reviewed_at:
        return "这份作业已经确认过了"
    reviewed = int(db.scalar(
        select(func.count()).select_from(HomeworkGradeItem).where(
            HomeworkGradeItem.grade_id == grade.id,
            HomeworkGradeItem.run_no == int(grade.item_run or 0),
            HomeworkGradeItem.reviewed_at.is_not(None))
    ) or 0)
    if reviewed:
        return f"你已经逐题复核过 {reviewed} 道题"
    marked = int(db.scalar(
        select(func.count()).select_from(HomeworkGradeMark).where(
            HomeworkGradeMark.grade_id == grade.id,
            HomeworkGradeMark.created_by == "teacher")
    ) or 0)
    if marked:
        return f"你在这份作业上画过 {marked} 处批注"
    return ""


def launch(db: Session, grade: HomeworkGrade, force: bool = False) -> bool:
    """认领 + 起后台线程。**已在跑就什么都不做**（前端连点两下不该跑两遍）。

    为什么用进程内的集合而不是只看 `status`：进程崩过之后库里会留下一个
    永远 `running` 的僵尸（没人写它了）。以「本进程里真的有这么个线程」为准，
    僵尸就能被重新认领 —— 否则这份作业再也批不了。

    `force=False` 时，若这份上还有老师亲手做过的东西，抛 409 让人先确认
    （见 `_human_work_on`）。**必须是关键字/默认值**，不能占位置参数 ——
    调用方一直是 `launch(db, grade)` 两个参数。
    """
    # ★ 开批前最后一道门：依据是**可以被单独删掉**的（DELETE /basis/{fid}），
    #   删完库里 mode 还是 key/rubric。没有这道门，一份「按我的答案判」的任务会在
    #   依据为空的情况下开跑 —— 模型退回自己解题，结果却标着「按老师答案判」，
    #   那是拿错标准批学生。改依据（patch_setup）**故意不查**（会和「AI 模式下
    #   不许传依据」互锁），所以「改到空」「后来被删空」全靠这一道门兜住。
    missing = _missing_basis(db, grade)
    if missing:
        raise GradeError(422, _missing_basis_msg(missing))
    # ★ 第二道门（0038）：这一份上已经有老师的劳动时，重批（成功后）会连题带标注一起
    #   换掉，所以要先问过。**抛在线程之前** —— 被拦下时不能已经起了一个后台任务。
    #   failed / partial / 没复核过的 reviewing 一律直接放行：那是「重试」，不是「覆盖」。
    if not force:
        why = _human_work_on(db, grade)
        if why:
            raise GradeError(
                409,
                f"{why} —— 重新批改会清掉逐题复核记录与批注"
                "（旧结果会在新一轮全部成功后才被替换，失败则原样保留）。"
                "确认要重跑请带 force=true 再来一次。")
    with _run_lock:
        if grade.id in _running:
            return False
        _running.add(grade.id)
        # ⚠️ 上一次留下的「终止」标记必须清掉。理论上 _cancel 在收尾时就 discard 了，
        #    但线程被强杀 / 上次 _finalize 没走到时会留下 —— 不清的话新的一开批
        #    就立刻自我终止，现象是「点开始 → 一秒钟就失败」。
        _cancel.discard(grade.id)
    # 重跑＝重来：进度清零、回到 queued。
    # ⚠️ 这里**不动 reviewed_at**。以前开批就把它清空，于是"重批失败"也会把
    #    "已确认"一起抹掉 —— 而失败时旧结果其实原样留着（见 _settle_run）。
    #    现在由换代成功那一刻作废（_settle_run 的 keep 分支），语义与数据才对得上。
    grade.status = "queued"
    grade.done = grade.failed = 0
    grade.error = ""
    grade.finished_at = None
    db.commit()
    threading.Thread(target=run_grade, args=(grade.id,), daemon=True).start()
    return True


def run_grade(gid: int) -> None:
    """后台线程入口：**逐页并行识别，本线程串行写库**。

    线程里不碰请求会话（SQLAlchemy 的 Session 不能跨线程），每个写函数自己
    `SessionLocal()` 新建再 close —— 与 `batch_page` 同一套。
    """
    try:
        _run_grade(gid)
    finally:
        with _run_lock:
            _running.discard(gid)
            _cancel.discard(gid)      # 标记绝不能留到下一次开批


def _run_grade(gid: int) -> None:
    run_no = 0            # 先给个 0：异常路径也要能安全地传给 _finalize（0 = 不结账）
    db = SessionLocal()
    try:
        grade = db.get(HomeworkGrade, gid)
        if grade is None:
            return
        ready, why = _ai_ready()
        if not ready:
            # 连模块都没有：**不清旧结果**。清了又没有新结果顶上，
            # 等于把老师上次的判读连痕迹一起抹掉。
            grade.status = "failed"
            grade.error = why
            grade.finished_at = _now()
            db.commit()
            return
        grade.status = "running"
        grade.error = ""
        db.commit()

        slots = _page_slots(db, grade)
        grade.total = len(slots)
        if not slots:
            grade.status = "failed"
            grade.error = "这份作业没有可看的提交件（原件是不是被删了？）"
            grade.finished_at = _now()
            db.commit()
            return
        # 这一轮写进哪一代（0038）：只增，绝不覆盖上一代。
        # ⚠️ 这里**不再删旧题**。以前一进门就 delete + commit，然后才起线程调 AI ——
        #    中途任何一页失败，上一次的逐题判读连同挂在上面的批注就再也拿不回来了。
        #    现在旧代一直在，"留谁"由 _finalize → _settle_run 在收尾时一次性决定：
        #    新一轮**全部成功**才换指针并删旧代。
        run_no = int(db.scalar(
            select(func.max(HomeworkGradeItem.run_no))
            .where(HomeworkGradeItem.grade_id == gid)) or 0) + 1
        base_ctx = _ctx_base(db, grade)
        curriculum_id = grade.curriculum_id
        # 框必须在关 session 之前读成纯 dict —— 线程里不许碰 ORM 对象。
        # 空 dict = 一页都没画框 = 整条流程退回老口径（整页一次判）。
        # 这里读成**块**（一题可多段），跨页题的几段由起始页那个线程一起处理。
        by_page = blocks_by_page(db, gid)
        # 「不送 AI」的两级（0030）。在这里就过滤掉，线程里不再判断 ——
        # 线程里判断的话，模型调用和裁图都已经发生了，跳过等于没跳过。
        skip_pages = set(skipped_pages_of(grade))
        by_page, noop_pages = _apply_skips(by_page, skip_pages)
    finally:
        db.close()

    slots_by_pno = {int(s["pno"]): s for s in slots}
    done = failed = 0
    first_err = ""
    canceled = False
    # ⚠️ 刻意不用 `with ThreadPoolExecutor(...)`：那个写法退出时会**等所有页跑完**，
    #    老师点了「终止」却要干等十几页 AI 调用 —— 那就不是终止了。
    #    改成显式 shutdown(wait=False, cancel_futures=True)：还没起跑的页当场作废。
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        futures = {}
        for slot in slots:
            pno = int(slot["pno"])
            if is_canceled(gid):
                canceled = True
                break
            if pno in skip_pages or pno in noop_pages:
                # 「这一页不看」也要占一个 future：否则 done 永远追不上 total，
                # 任务就卡在 running 里出不来。返回空结果 = 读完但没批（0 题）。
                futures[pool.submit(lambda: ([], ""))] = slot["pno"]
                continue
            futures[pool.submit(_run_one_page, gid, slot, base_ctx,
                                by_page.get(pno), slots_by_pno)] = slot["pno"]
        for fut in as_completed(futures):
            # ★ 终止：跳出收集循环。**已经在跑的那几个线程没法掐断**（一次 AI 调用
            #   二三十秒，Python 没有安全的线程 kill），但剩下的会被 cancel_futures
            #   立刻作废。所以「点终止」的实际等待 ≈ 一个页的时间，不是一整份。
            if is_canceled(gid):
                canceled = True
                break
            pno = futures[fut]
            try:
                items, err = fut.result()
            except Exception as e:               # noqa: BLE001
                items, err = [], f"{type(e).__name__}: {e}"
            if err:
                failed += 1
                first_err = first_err or f"第 {pno} 页：{err}"
            else:
                try:
                    _write_page_items(gid, pno, items, curriculum_id, run_no)
                    # ⚠️ 一页 0 道题也算 done：空白页/纯页眉确实被读完了。
                    #    done 是页数，不是题目数 —— 别在这里改成 len(items)。
                    done += 1
                except Exception as e:           # noqa: BLE001
                    failed += 1
                    first_err = first_err or f"第 {pno} 页写库失败：{e}"
            _bump(gid, done, failed)
    except Exception as e:                           # noqa: BLE001
        _finalize(gid, done, first_err, abort=f"批改线程异常终止：{e}", run_no=run_no)
        _renumber(gid)
        return
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    # ⚠️ 顺序是 **先 _finalize（结账/换代）再 _renumber**：
    #    只有结完账才知道该给哪一代排 seq。反过来的话，重批成功时排的是旧代，
    #    新一代的 seq 会一直停在 pno*1000+idx —— 顺序看着还对，但"1..N 收口"这条
    #    保证就没了。
    if canceled:
        _finalize(gid, done, first_err, canceled=True, run_no=run_no)
        _renumber(gid)
        return
    _finalize(gid, done, first_err, run_no=run_no)
    _renumber(gid)


def _run_one_page(gid: int, slot: dict, ctx_base: dict,
                  blocks: list[dict] | None = None,
                  slots_by_pno: dict | None = None) -> tuple[list[dict], str]:
    """在一个工作线程里处理一页：渲染页图 + 调 AI。**不碰数据库**，纯 I/O。

    ⚠️⚠️ 到处都是 `is_canceled(gid)` 的检查点 —— 这不是啰嗦，是「终止」能不能用的关键。
    只在主循环的两个地方检查是不够的：排队的页虽然会被 cancel_futures 作废，
    但**已经在跑的那一页**要跑完才会走到下一个检查点（一页 14 个块 ≈ 2.5 分钟）。
    所以真正的检查粒度得下到这里：**块与块之间**。老师点终止，最坏只等一个块
    的 AI 调用（几十秒），而不是一整页。

    ⚠️ 被终止时返回 `([], "")` 而不是半截结果：主循环已经决定 break，这部分结果
       不会写库，留个半截只会让 `_finalize` 的口径变复杂。

    两种口径：
      · **有块**（`blocks` 非空）→ 一块一裁一切。有效分辨率翻几倍、
        题号由块绑定、块外内容根本看不见（跨题污染从物理上消失）。
        跨页题的几段在这里**竖拼成一张图**再送 —— 与批量录题的 blocks 同一套语义。
      · **没块** → 保持老行为：整页一次判。老记录、没画框的人零影响。

    ⚠️ 块只归它的**第一段所在页**（`blocks_by_page` 就是这么分的），
    否则跨页题会被两页线程各批一次、结果互相覆盖。
    ⚠️ 单块失败**不毁整页**：失败的那块留一条 ungradable 占位（老师看得见），
    其余块照常出结果。只有**一个都没成**才把整页算失败 —— 那种情况多半是
    接口挂了 / 没配，重试整页才有意义。
    """
    path = slot["path"]
    if path is None or not Path(path).exists():
        return [], "原件不在了（可能已被删除）"
    if is_canceled(gid):
        return [], ""
    try:
        # 页图走适配层（AGPL 的 pymupdf 只准在 adapters/pdf.py 里 import）。
        # 缓存目录按 gid + 文件分，见 grade_dir 的注释。
        png = pdf_adapter.render_page(str(path), int(slot["local"]), str(slot["cache_dir"]))
    except Exception as e:                           # noqa: BLE001
        return [], f"页图渲染不出来（{type(e).__name__}: {e}）"

    pno = int(slot["pno"])
    if is_canceled(gid):
        return [], ""
    if not blocks:
        return _recognize_page(png, {**ctx_base, "page_no": pno})

    lookup = dict(slots_by_pno or {})
    lookup.setdefault(pno, slot)

    items: list[dict] = []
    good = 0
    first_err = ""
    for block in blocks:
        if is_canceled(gid):
            return [], ""
        label = str(block.get("label") or (int(block.get("seq") or 0) + 1))
        tile = _crop_block(block, lookup, Path(slot["cache_dir"]))
        if tile is None:
            first_err = first_err or f"第 {label} 题的框不可用（太小、画在纸外，或原件读不出来）"
            items.append(_region_placeholder(block, "这个框裁不出内容 —— 框可能画到了纸外或太小"))
            continue
        ctx = {**ctx_base, "page_no": pno, "region": True, "region_label": label}
        if block.get("cross_page"):
            # 让提示词知道「这一张图是两页拼起来的」：否则模型看到中间的白缝
            # 会以为题目到此为止，把下半段当另一道题丢掉。
            ctx["span_pages"] = list(block.get("pages") or [])
        try:
            got, err = _recognize_region(str(tile), ctx)
        except Exception as e:                       # noqa: BLE001
            got, err = [], f"{type(e).__name__}: {e}"
        # 一块判完立刻再看一眼终止旗：一堆积一块地等，才是「点了没反应」的来源。
        if is_canceled(gid):
            return [], ""
        if err:
            first_err = first_err or err
            items.append(_region_placeholder(block, err))
            continue
        if not got:
            # 框画在空白处 / 这一块确实没题。**不是错误**，但要留痕。
            items.append(_region_placeholder(block, "这个框里没读到题目 —— 框画空了？"))
            continue
        it = got[0]
        # 题号绑定：老师填的 q_no 一律优先，模型认的那个只当兜底。
        # 这是「消掉题号错配」的关键一步 —— 学生把第 3 题写成第 8 题也不影响归属。
        if str(block.get("q_no") or "").strip():
            it["q_no"] = str(block["q_no"]).strip()
        elif not str(it.get("q_no") or "").strip():
            it["q_no"] = label
        good += 1
        items.append(it)

    if good == 0 and first_err:
        return [], first_err
    return items, ""


# ---------------------------------------------------------------- 老师改题
def _invalidate_transcription(it: HomeworkGradeItem, new_text: str) -> None:
    """老师把识别错的字改对了 —— **这一题的旧判定必须整块作废**。

    为什么必须清 basis / error_reason / score：它们全都建立在**旧原文**上。
    留着会出现"依据引用了学生根本没写过的句子"，导出给家长时这是最难看的一种错。
    `transcription_version` +1 是给下游看的信号：这条题的转写已经和模型当初看到的不一样了。
    """
    it.student_answer = new_text
    it.verdict = "ungradable"       # 一等状态，不是错误分支：没依据就不下结论
    it.score = None                 # 旧分数按旧答案算的，留着就是错分的定论
    it.basis = ""
    it.error_reason = ""
    it.confidence = "low"
    it.status = "pending"           # 要重新判，回到待复核
    it.transcription_version = int(it.transcription_version or 1) + 1
    flags = _json_list(it.flags)
    if "retranscribed" not in flags:
        flags.append("retranscribed")
    it.flags = json.dumps(flags, ensure_ascii=False)


def _resolve_node(db: Session, it: HomeworkGradeItem) -> None:
    """考点改名后 node_id 得跟着走，否则掌握度会挂到旧节点上（改了名却统计进旧知识点）。"""
    grade = db.get(HomeworkGrade, it.grade_id)
    names, node_id, _cur = knowledge.resolve_kp(
        db, [it.kp_name], grade.curriculum_id if grade is not None else None, fuzzy=True)
    if names:
        it.kp_name = names[0]
    it.node_id = node_id


def patch_item(db: Session, iid: str, payload: GradeItemPatch) -> HomeworkGradeItem:
    """老师改一道题。**没传的字段 = 不改**（同 ExamPatch / PlanPatch 的语义）。"""
    it = db.get(HomeworkGradeItem, iid)
    if it is None:
        raise GradeError(404, "这道题不存在")
    fields = payload.model_dump(exclude_unset=True)

    if "student_answer" in fields:
        new_text = fields.pop("student_answer") or ""
        # 相同文本不触发作废：老师只是点了保存、或前端把整条回传了一遍，
        # 不该因此把已经看过的判定冲掉。
        if new_text != (it.student_answer or ""):
            _invalidate_transcription(it, new_text)

    if "verdict" in fields:
        it.verdict = _verdict(fields["verdict"])
        # 老师亲手判的，置信度就不该再是模型那个 low/high —— 显式置 high
        it.confidence = "high"
    if "score" in fields:
        it.score = fields["score"]          # 显式传 null = 清空分数，这是有意义的操作
    if "qtype" in fields:
        it.qtype = _qtype(fields["qtype"])
    if "kp_name" in fields:
        it.kp_name = (fields["kp_name"] or "").strip()
        _resolve_node(db, it)
    if "error_reason" in fields:
        it.error_reason = fields["error_reason"] or ""
    if "tags" in fields:
        it.tags = json.dumps(knowledge.clean_tags(fields["tags"]), ensure_ascii=False)
    if "status" in fields:
        it.status = fields["status"]

    it.reviewed_at = _now()
    db.commit()
    return it


def rerun_item(db: Session, iid: str) -> HomeworkGradeItem:
    """只重批一道题：重识别它所在的那一页，然后只换掉**这一题**的结果。

    为什么不整份重跑：老师只改了一道题的错字，别的题（可能已逐题确认过）不该跟着重置。
    同一页的其他题会被顺带识别出来，但**结果丢弃** —— 它们没有要求重批。

    ⚠️ 同步执行（会阻塞 8~35 秒）。单题重批是老师盯着看的操作，起线程反而要
       前端额外做轮询；这里直接等，返回时结果已经落库。

    TODO（依赖 grade_ai 的契约）：
      老师的转写修正无法传给模型（`recognize_page` 的 ctx 只有题干级信息，
      没有"这一题的正确答案文本"）。所以改过字的题重批时，判定仍基于模型的 OCR；
      本期只能保证**不覆盖老师的修正**（见下面的 keep_answer）。
    """
    it = db.get(HomeworkGradeItem, iid)
    if it is None:
        raise GradeError(404, "这道题不存在")
    ready, why = _ai_ready()
    if not ready:
        raise GradeError(503, why)
    grade = db.get(HomeworkGrade, it.grade_id)
    if grade is None:
        raise GradeError(404, "批改记录不存在")
    if grade.status in ("queued", "running"):
        raise GradeError(409, "整份还在批改中，等它跑完再单题重批")

    slots = _page_slots(db, grade)
    slot = next((s for s in slots if s["pno"] == it.page_no), None)
    if slot is None:
        raise GradeError(422, f"找不到第 {it.page_no} 页（原件可能已被删除）")

    ctx = {**_ctx_base(db, grade), "page_no": slot["pno"]}
    # 有块（画过框）的页必须走「按块批」—— 否则重批会退回整页口径，题号对不上，
    # 还会用一次便宜的整页结果覆盖掉当初按块批出来的、更准的那一版。
    by_page = blocks_by_page(db, grade.id)
    blocks = by_page.get(int(it.page_no))
    if blocks is None:
        # 这道题可能是**跨页块的下半段**：它入库时记在起始页，但页号也可能
        # 因为老数据/手工改过而对不上。扫一遍：哪个块的段跨到了这一页，
        # 就用那个块的起始页 —— 否则会静默退回整页口径，重批反而更差。
        for pno, bls in by_page.items():
            if any(any(int(s["page_no"]) == int(it.page_no) for s in b["segments"])
                   for b in bls):
                blocks = bls
                slot = next((s for s in slots if s["pno"] == pno), slot)
                ctx = {**ctx, "page_no": int(pno)}
                break
    items, err = _run_one_page(grade.id, slot, ctx, blocks or [],
                               {int(s["pno"]): s for s in slots})
    if err:
        raise GradeError(422, f"这页没批成：{err}")

    q_no = (it.q_no or "").strip()
    hit = next((r for r in items if (str(r.get("q_no") or "").strip() == q_no and q_no)), None)
    if hit is None and len(items) == 1:
        # 题号是模型自己写的，同一页重批时可能从 "3" 变成 "3."，不值得为此报错。
        hit = items[0]
    if hit is None:
        raise GradeError(
            422,
            f"这页重新识别后找不到第 {q_no or '?'} 题"
            f"（模型这次给出 {len(items)} 道题）—— 请整份重批",
        )

    # 老师改过转写（version > 1）：**不让 OCR 盖回去**。模型这次可能还是把 8 读成 3。
    keep_answer = int(it.transcription_version or 1) > 1

    it.qtype = _qtype(hit.get("qtype")) or it.qtype
    it.stem = str(hit.get("stem") or it.stem or "")
    it.correct_answer = str(hit.get("correct_answer") or "")
    it.verdict = _verdict(hit.get("verdict"))
    it.score = _num(hit.get("score"))
    it.full_score = _num(hit.get("full_score"))
    it.basis = str(hit.get("basis") or "")
    it.figure_note = str(hit.get("figure_note") or "")
    it.confidence = _confidence(hit.get("confidence"))
    it.error_reason = str(hit.get("error_reason") or "")
    it.raw = hit.get("raw") if isinstance(hit.get("raw"), str) else json.dumps(
        hit.get("raw") if hit.get("raw") is not None else hit, ensure_ascii=False, default=str)
    flags = [str(x) for x in (hit.get("flags") or []) if str(x).strip()]
    if keep_answer and "retranscribed" not in flags:
        flags.append("retranscribed")
    it.flags = json.dumps(flags, ensure_ascii=False)
    if not keep_answer:
        it.student_answer = str(hit.get("student_answer") or "")
    if (hit.get("kp_name") or "").strip():
        it.kp_name = str(hit["kp_name"]).strip()
        _resolve_node(db, it)
    # 新结果要重新过一遍人眼；question_id 保留（挂哪道题是老师的决定，重批不改它）。
    it.status = "pending"
    it.reviewed_at = None
    db.commit()
    return it


def to_bank(db: Session, iid: str, payload: GradeToBankIn) -> HomeworkGradeItem:
    """把一道错题挂到题库**已有的题**上，并打标签（B1：不自动建题）。

    标签两处都要写：`item.tags` 是这次作业的错因标签，`question.tags` 是题目的
    长期标签 —— 只写一处的话，要么下次批改看不到上次错在哪，要么题库里筛不出来。
    """
    it = db.get(HomeworkGradeItem, iid)
    if it is None:
        raise GradeError(404, "这道题不存在")
    q = db.get(Question, payload.question_id)
    if q is None:
        raise GradeError(404, "题库里没有这道题（错题回存只挂已有题，不自动建题）")

    it.question_id = q.id
    add = knowledge.clean_tags(payload.tags)
    if add:
        it.tags = json.dumps(
            knowledge.clean_tags(_json_list(it.tags) + add), ensure_ascii=False)
        q.tags = json.dumps(
            knowledge.clean_tags(_json_list(q.tags) + add), ensure_ascii=False)
    # 老师把它挂进题库 = 对这一条结果明确采纳，所以置 approved。
    # 但整份批改依然没到 done —— 统计口径读的是 grade.status，不会因此提前生效。
    it.status = "approved"
    it.reviewed_at = _now()
    db.commit()
    return it


# ---------------------------------------------------------------- 标注
# 批注图片的 URL 前缀。**上传端点、清洗函数、前端拼 URL 三处共用这一个字符串**
# （前端在 GradeMarkLayer 里另有同名常量注释）—— 各写一份的话，改了一处另两处
# 就静默拒绝 / 静默 404，表现都是「插进卷面的图不显示」，而且不报错。
MARK_IMAGE_PREFIX = "/api/mark-images/"


def _clean_mark_image(url: str | None) -> str:
    """只认本系统自己发出的批注图 URL，别的一律收成空串。

    为什么必须收口：这个字段会直接进前端 `img.src`。放任存 `http://别的站/x.png`
    就等于「打开一份批改」会自动去拉外部资源（跟踪像素 / 内网探测），
    而库里那条记录看起来还是一条正常批注。只认「自家前缀 + 纯文件名」就够了。
    """
    s = (url or "").strip()
    if not s.startswith(MARK_IMAGE_PREFIX):
        return ""
    name = s[len(MARK_IMAGE_PREFIX):]
    # 不许带子路径、不许 `..` —— 服务端点本身只按 basename 取文件，这里提前挡一层，
    # 免得库里存进一条「长得像 URL、其实指向别处」的记录。
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return ""
    return MARK_IMAGE_PREFIX + name


def save_mark_image(data: bytes) -> dict:
    """老师插到卷面上的图片落盘，返回 `{url, name, size_bytes}`。

    校验（魔数 / 大小上限）全部复用 `images.save_image` —— 与补答案传图同一套，
    别在这里自己 sniff：多一套判定就多一条「某种格式能传、另一种不能」的缝。
    """
    saved = images.save_image(data, config.GRADE_MARKS_DIR, prefix="gm")
    return {"url": MARK_IMAGE_PREFIX + saved["name"], **saved}


def mark_image_path(name: str) -> Path:
    """批注图片的真实路径（服务端点用）。只取 basename，杜绝路径穿越。"""
    return config.GRADE_MARKS_DIR / os.path.basename(name or "")


def _norm_geo(values) -> list[int]:
    """坐标一律 0~1000 的整数（按页归一化，前端 viewBox 直接吃）。

    纯数值收口，不 import 任何图像库：这里只是在"存"坐标，不画也不量。
    越界的夹回 0~1000 —— 前端算出来的框偶尔会带 -0.4 这种，存进去就会画到纸外。
    """
    out: list[int] = []
    for v in values or []:
        try:
            out.append(int(max(0, min(1000, round(float(v))))))
        except (TypeError, ValueError):
            continue
    return out


def _mark_row(grade: HomeworkGrade, payload: GradeMarkIn, created_by: str) -> HomeworkGradeMark:
    """一条标注的**构造**（不 commit）。单条与批量走同一个构造器 ——
    两份各写一遍的话，`_norm_geo` 早晚只有一处被改到，表现是「批量补发的坐标夹不住」。"""
    return HomeworkGradeMark(
        owner_id=config.OWNER_ID,
        grade_id=grade.id,
        item_id=payload.item_id or None,
        page_no=int(payload.page_no or 1),
        kind=payload.kind,
        geo=json.dumps(_norm_geo(payload.geo)),
        points=json.dumps(_norm_geo(payload.points)),
        text=payload.text or "",
        # ★ 图片只在 kind="image" 时才收：否则一条 `kind=ink` 的记录会带着一张
        #   「永远不显示、却一直占着盘」的图，排查时只看 kind 根本找不到它。
        image=_clean_mark_image(payload.image) if payload.kind == "image" else "",
        color=payload.color or "",
        # 铂笔粗细：0 = 走样式表默认；负数/天文数字都夹回来，否则SVG里这一笔会消失或扑屏。
        width=max(0.0, min(200.0, _num(payload.width) or 0.0)),
        # 这个接口的调用方是批改页（老师），AI 层不写标注 —— 它只回文字结果，
        # 坐标由前端"模型给句子 → 老师点/拖"那条线来定。
        created_by=created_by,
        flags="[]",
        created_at=_now(),
    )


def add_mark(db: Session, gid: int, payload: GradeMarkIn, created_by: str = "teacher") -> HomeworkGradeMark:
    grade = get_grade(db, gid)
    if payload.item_id:
        it = db.get(HomeworkGradeItem, payload.item_id)
        if it is None or it.grade_id != grade.id:
            raise GradeError(422, "这条标注挂的题不属于这份作业")
    m = _mark_row(grade, payload, created_by)
    db.add(m)
    db.commit()
    return m


def add_marks(db: Session, gid: int, payload, created_by: str = "teacher") -> list[HomeworkGradeMark]:
    """一次补发多条标注（批改页本地草稿队列的出口）。**一次 commit**。

    ⚠️ **不去重**：补发方（前端 `reconcile`）负责只发「服务端还没有的」。
       服务端要是自己猜「这条是不是已经有了」，猜错的方向是把老师的两笔
       并成一笔 —— 而重一点的代价只是多一条，重一笔的代价是**少一笔批注**。
    ⚠️ 顺序即落库顺序：同一位置后画的要盖在上面，所以按传入顺序 add。
    """
    grade = get_grade(db, gid)
    rows = list(getattr(payload, "marks", None) or [])
    if not rows:
        return []
    if len(rows) > MAX_MARKS_PER_BATCH:
        raise GradeError(
            422,
            f"一次最多补发 {MAX_MARKS_PER_BATCH} 条标注，这次有 {len(rows)} 条"
            "（本地草稿攒太多了，先分两次补）",
        )

    # item_id 一次查完：逐条 db.get 在补发几十条时会变成几十次往返
    ids = {str(p.item_id) for p in rows if p.item_id}
    if ids:
        alive = {
            str(it.id) for it in db.scalars(
                select(HomeworkGradeItem).where(
                    HomeworkGradeItem.grade_id == grade.id,
                    HomeworkGradeItem.id.in_(ids),
                )
            ).all()
        }
        missing = ids - alive
        if missing:
            raise GradeError(422, "有标注挂的题不属于这份作业（可能这一遍已经重批过了）")

    made = []
    for p in rows:
        m = _mark_row(grade, p, created_by)
        db.add(m)
        made.append(m)
    db.commit()
    return made


def _mark_or_404(db: Session, mid: int) -> HomeworkGradeMark:
    m = db.get(HomeworkGradeMark, int(mid))
    if m is None:
        raise GradeError(404, "标注不存在")
    return m


def patch_mark(db: Session, mid: int, payload: GradeMarkPatch) -> HomeworkGradeMark:
    m = _mark_or_404(db, mid)
    fields = payload.model_dump(exclude_unset=True)
    if "geo" in fields:
        m.geo = json.dumps(_norm_geo(fields["geo"]))
    if "points" in fields:
        m.points = json.dumps(_norm_geo(fields["points"]))
    if "text" in fields:
        m.text = fields["text"] or ""
    if "image" in fields:
        m.image = _clean_mark_image(fields["image"])
    if "color" in fields:
        m.color = fields["color"] or ""
    if "kind" in fields:
        m.kind = fields["kind"]
        # 从「图片」改成别的形状 = 那张图再没有任何入口，字段跟着清掉。
        # ⚠️ 文件**不删** —— 老师用 Ctrl+Z 撤销后要能重新指回来（见 delete_mark 的说明）。
        if fields["kind"] != "image":
            m.image = ""
    # 老师动过的标注就归老师：模型给的框只可信到"哪一带"，拖动之后不能再算 AI 猜的。
    m.created_by = "teacher"
    db.commit()
    return m


def delete_mark(db: Session, mid: int) -> None:
    """删一条标注。**只删库里的行，不删它指向的图片文件**。

    为什么图片不跟着删（2026-11-06 的决定）：
      · 老师是要「撤销」的（Ctrl+Z 就是删掉刚插的那一张），文件没了就再也恢复不出来 ——
        撤销反悔的代价是「图彻底丢了」，而留着的代价只是几百 KB 磁盘。
      · 项目里所有删除都是「库先改、文件后删」的引用计数口径（services/crops.py）。
        批注图的主人是批注行，可一条图只被一行引用，没有第二处能证明「还有人要它」，
        所以这里干脆不做回收 —— 谁要做清理，请写一条「扫 GRADE_MARKS_DIR 减全库
        homework_grade_marks.image」的独立任务，别塞进删除路径。
    """
    m = _mark_or_404(db, mid)
    db.delete(m)
    db.commit()


# ---------------------------------------------------------------- 确认
def confirm_grade(db: Session, gid: int, payload: GradeConfirmIn) -> HomeworkGrade:
    """老师确认整份。**这是唯一让结果进入统计口径的开关**（掌握度 / 家长稿）。

    待复核的题一并置 approved：整份都确认了，还留着 pending 会让下游
    "只数 approved"的口径把题漏掉。明确驳回过的（rejected）保持不动。

    TODO：`payload.note`（老师想留一句话）目前没有落点 —— `homework_grades`
    没有备注列，加列要动迁移，不在本次改动范围内。传上来先收下、不存。
    """
    grade = get_grade(db, gid)
    if grade.status in ("queued", "running"):
        raise GradeError(409, "还在批改中，等这一遍跑完再确认")
    if grade.status == "failed":
        raise GradeError(422, "这份作业整份都没批成，没有可确认的结果")

    now = _now()
    pending = db.scalars(
        select(HomeworkGradeItem).where(
            HomeworkGradeItem.grade_id == grade.id,
            # 只确认**显示中的那一代**（0038）。崩溃/重批留下的残留世代若在这里被一起
            # 置成 approved，就成了"没人看过却已确认"的结果，而界面上根本看不到它。
            HomeworkGradeItem.run_no == int(grade.item_run or 0),
            HomeworkGradeItem.status == "pending",
        )
    ).all()
    for it in pending:
        it.status = "approved"
        it.reviewed_at = now
    grade.status = "done"
    grade.reviewed_at = now
    # ⚠️ 不回填 score / full_score：一期只判对错不给分，逐题分数多半是 NULL，
    #    算个总分出来就是把"没判"当成"0 分"（见 models 里 score 可空的理由）。
    db.commit()
    return grade


# ---------------------------------------------------------------- 保存点 / 断点续改
#
# 用户 2026-12-02：「批改文档要支持手动保存和自动保存；存下来的文档可能是没批改完
# 的半成品，这是允许的；之后重新打开这个半成品，要能接着上次的进度继续批改。
# 自动保存每半小时一次。半成品就存在作业存档里，作为正式作业 —— 所以在作业存档处
# 直接加「继续批改」入口，而不是另设草稿区。」
#
# ★ 这一整节的前提：**没有「草稿」，也没有第二份正文**。
#   判定 / 笔迹 / 框 / 跳过页都是即时落库的（见 models 里 progress_at 的说明），
#   一条 `homework_grades` 行本来就是一份半成品。所以这里既不新开表、也不复制内容，
#   只回答两个问题：① 这份算不算「还没干完」 ② 老师上次存到几点。

# 一定算「没干完」的三个状态：正在跑 / 批完待核对 / 部分页失败
RESUMABLE_STATUSES = ("running", "reviewing", "partial")

# 「建档了但可能没人动过」的那个状态。真实库里躺着一批调试留下的空壳
# （total=4、done=0、没线没框没笔迹，33 条）—— 把它们列成半成品，老师打开学生页
# 会看到一屏「未完成」，而里面一件事都没干过。所以这一个状态要再问一句「动过没有」。
QUEUED_STATUS = "queued"


def _teacher_work(db: Session, gids: list[int]) -> dict[int, tuple[int, int]]:
    """每份批改「老师动过多少」：`{gid: (框/段数, 笔迹数)}`。

    一次查完，不逐份 N+1 —— 一个学生的存档可能几十条，逐条数会让学生页多出
    几十次查询（`archive_store.list_for_student` 的注释里踩过同一个坑）。

    ⚠️ 只数**老师画的**：AI 判的框在 `blocks_of` 里现算，本来就不在这两张表里，
       所以这里数出来的一定是老师的劳动（分割线/框 = regions，笔迹 = marks）。
    """
    out: dict[int, tuple[int, int]] = {int(g): (0, 0) for g in gids}
    if not gids:
        return out
    for gid, n in db.execute(
        select(HomeworkGradeRegion.grade_id, func.count())
        .where(HomeworkGradeRegion.grade_id.in_(gids))
        .group_by(HomeworkGradeRegion.grade_id)
    ).all():
        cur = out.get(int(gid), (0, 0))
        out[int(gid)] = (int(n), cur[1])
    for gid, n in db.execute(
        select(HomeworkGradeMark.grade_id, func.count())
        .where(HomeworkGradeMark.grade_id.in_(gids))
        .group_by(HomeworkGradeMark.grade_id)
    ).all():
        cur = out.get(int(gid), (0, 0))
        out[int(gid)] = (cur[0], int(n))
    return out


def is_unfinished(grade: HomeworkGrade, regions: int = 0, marks: int = 0) -> bool:
    """这份批改该不该出现在「继续批改」里。**判据唯一出处**（前端不再抄一份）。

    · running / reviewing / partial —— 算。分别是「正在跑」「批完了没核对」
      「有页没批出来」，三种都还有活要干。
    · queued —— **只有真有人动过才算**（画过线/框、画过笔迹，或者登记过保存点）。
      空壳记录（建档后一次都没打开）不算：那不是半成品，是没开始。
    · done / failed —— 不算。一个已经确认过，一个整份没批成（要重批，不是「继续」）。
    """
    st = str(grade.status or "")
    if st in RESUMABLE_STATUSES:
        return True
    if st == QUEUED_STATUS:
        return bool(regions or marks or grade.progress_at)
    return False


def _work_summary(db: Session, grade: HomeworkGrade) -> dict:
    """这一份「干到哪一步了」：题目数 / 已核对数 / 笔迹数 / 页数。单份用。"""
    items, reviewed = 0, 0
    row = db.execute(
        select(func.count(),
               func.sum(case((HomeworkGradeItem.status == "approved", 1), else_=0)))
        .where(HomeworkGradeItem.grade_id == grade.id,
               # 只数**显示中的那一代**（0038）：重批期间库里同时有两代，
               # 不筛会把两批题加在一起，「12 题里核对了 20 题」这种数就出来了。
               HomeworkGradeItem.run_no == int(grade.item_run or 0))
    ).one()
    items = int(row[0] or 0)
    reviewed = int(row[1] or 0)
    reg, marks = _teacher_work(db, [grade.id]).get(grade.id, (0, 0))
    return {"items": items, "reviewed": reviewed, "marks": marks, "regions": reg}


def mark_progress(db: Session, gid: int, auto: bool = False) -> dict:
    """登记一次「保存进度」。手动保存与每半小时的自动保存**走同一条路**。

    ⚠️ 它**不写任何批改内容**：判定、笔迹、框在点下去的那一刻就已经在库里了
       （workbench 那边「保存」做的事是「把本机还没送出去的补发掉 + 存下分割草稿」，
       这一层看不到那些）。所以这里是幂等的 —— 重复调用只刷新时间戳。
    ⚠️ `done` / `failed` 不登记，但**不抛异常**：自动保存每半小时跑一次，
       抛异常就是每半小时弹一次错。回一句人话（`why`），前端手动保存时照说不误。
    """
    grade = get_grade(db, gid)
    st = str(grade.status or "")
    if st in ("done", "failed"):
        why = ("这份已经确认过了，不用再保存" if st == "done"
               else "这份整份都没批成，重批一次才有进度可存")
        return {
            "id": grade.id, "saved_at": grade.progress_at, "auto": bool(auto),
            "status": st, "resumable": False, "why": why,
            "total": grade.total, "done": grade.done,
            **_work_summary(db, grade),
        }

    grade.progress_at = _now()
    db.commit()
    db.refresh(grade)
    out = {
        "id": grade.id,
        "saved_at": grade.progress_at,
        "auto": bool(auto),
        "status": st,
        "resumable": True,
        "why": "",
        "total": grade.total,
        "done": grade.done,
        **_work_summary(db, grade),
    }
    # 「上次保存」能不能用来接着改：算不算半成品是**同一把尺子**（is_unfinished），
    # 两处各判一次迟早会漂 —— 比如这边认 queued+有笔迹、那边不认。
    out["can_resume"] = is_unfinished(grade, out["regions"], out["marks"])
    return out


def unfinished_of_student(db: Session, sid: int, limit: int = 50) -> list[dict]:
    """这个学生**还没干完**的批改（新的在前）—— 学生页「作业存档 → 继续批改」吃这一份。

    与 `archive_store.list_for_student`（存档文件）并列：一份是「还没批完的活」，
    一份是「批完留档的 PDF」。老师要的是**同一个列表**里两种状态分得清，
    所以两边各自给数据、前端合并展示，不在库里硬塞成一张表
    （存档记录天生要有文件；半成品没有文件，硬塞一条空 `rel_path` 会让
     下载 / 预览 / 删除三条路都要加特例）。
    """
    rows = list(db.scalars(
        select(HomeworkGrade)
        .where(HomeworkGrade.student_id == int(sid),
               HomeworkGrade.owner_id == config.OWNER_ID,
               HomeworkGrade.status.in_(tuple(RESUMABLE_STATUSES) + (QUEUED_STATUS,)))
        .order_by(HomeworkGrade.id.desc())
        .limit(max(1, min(limit, 200)))
    ).all())
    if not rows:
        return []

    work = _teacher_work(db, [g.id for g in rows])
    # 逐题计数一次查完（同上，不 N+1）。run_no 要跟每份自己的 item_run 对，
    # 所以 join 回主表比较，不在 Python 里再筛一遍。
    counts: dict[int, tuple[int, int]] = {}
    for gid, n, rv in db.execute(
        select(HomeworkGradeItem.grade_id, func.count(),
               func.sum(case((HomeworkGradeItem.status == "approved", 1), else_=0)))
        .join(HomeworkGrade, HomeworkGrade.id == HomeworkGradeItem.grade_id)
        .where(HomeworkGradeItem.grade_id.in_([g.id for g in rows]),
               HomeworkGradeItem.run_no == HomeworkGrade.item_run)
        .group_by(HomeworkGradeItem.grade_id)
    ).all():
        counts[int(gid)] = (int(n or 0), int(rv or 0))

    # 课时信息（列表里要说清「这是哪节课的作业」）
    lids = {g.lesson_id for g in rows if g.lesson_id}
    meta: dict[int, tuple[str, str]] = {}
    if lids:
        for lid, topic, start_at in db.execute(
            select(Lesson.id, Lesson.topic, Lesson.start_at).where(Lesson.id.in_(lids))
        ).all():
            meta[lid] = (topic or "", start_at or "")

    out: list[dict] = []
    for g in rows:
        reg, marks = work.get(g.id, (0, 0))
        if not is_unfinished(g, reg, marks):
            continue          # queued 的空壳：建档了，但一次都没动过
        items, reviewed = counts.get(g.id, (0, 0))
        topic, start_at = meta.get(g.lesson_id or 0, ("", ""))
        out.append({
            "id": g.id,
            "student_id": g.student_id,
            "lesson_id": g.lesson_id,
            "homework_id": g.homework_id,
            "lesson_start_at": start_at,
            "lesson_topic": topic,
            "status": g.status,
            "pages": g.total,
            "done": g.done,
            "failed": g.failed,
            "items": items,
            "reviewed": reviewed,      # 已核对（点了「核对过」的题数）
            "marks": marks,            # 老师画的笔迹条数
            "regions": reg,            # 分割线/框的段数
            "progress_at": g.progress_at,
            "created_at": g.created_at,
            "finished_at": g.finished_at,
        })
    return out


# ---------------------------------------------------------------- 删一份批改
def delete_grade(db: Session, gid: int) -> dict:
    """**独立删掉一份批改**（连同它的逐题结果 / 笔迹 / 框 / 本机缓存）。

    用户 2026-12-02 点名：「继续批改也要能独立被删除」——不必先删作业记录，
    也不必等它跑完。删除是硬删：子表一律显式清（不单靠 SQLite 的 FK 级联，
    测试库/其他驱动的 pragma 不一定开着），磁盘上 `grades/<gid>/` 整个收走。

    两条要留住的：
      · `grade_archives`（已导出的 PDF 存档）**保留**，`grade_id` 置空 ——
        那是另一份工作成果，删工作记录不该连坐留档文件（与 0031 的 SET NULL 同口径）。
      · 正在跑的线程：先立终止旗，它随后写库时会发现记录没了而安静收场
        （`_write_page_items` 失败被吞、`_finalize` 见 get None 直接返回）。

    返回 `{"ok": True, "id": gid}`；不存在则 404（`get_grade` 抛 GradeError）。
    """
    grade = get_grade(db, gid)
    gid = int(grade.id)
    # 正在跑的先叫停（只是立旗，不等线程 —— 一次 AI 调用几十秒，删除不该等它）
    request_cancel(gid)

    # 本页插的图（kind=image）存在共享的 GRADE_MARKS_DIR，按文件名收走；
    # 同一张图只属于这一条标注，不收会一直占着盘。
    imgs = [m.image for m in db.scalars(
        select(HomeworkGradeMark).where(HomeworkGradeMark.grade_id == gid,
                                        HomeworkGradeMark.kind == "image")
    ).all() if (m.image or "").startswith(MARK_IMAGE_PREFIX)]

    db.execute(update(GradeArchive).where(GradeArchive.grade_id == gid).values(grade_id=None))
    db.execute(delete(HomeworkGradeMark).where(HomeworkGradeMark.grade_id == gid))
    db.execute(delete(HomeworkGradeRegion).where(HomeworkGradeRegion.grade_id == gid))
    db.execute(delete(HomeworkGradeItem).where(HomeworkGradeItem.grade_id == gid))
    db.execute(delete(HomeworkGradeFile).where(HomeworkGradeFile.grade_id == gid))
    db.delete(grade)
    db.commit()

    shutil.rmtree(grade_dir(gid), ignore_errors=True)
    for url in imgs:
        try:
            mark_image_path(url[len(MARK_IMAGE_PREFIX):]).unlink(missing_ok=True)
        except OSError:
            pass
    return {"ok": True, "id": gid}


# ---------------------------------------------------------------- 页图
def page_png(db: Session, gid: int, pno: int) -> Path:
    """取第 pno 页的 PNG（带磁盘缓存）。pno 是**整份作业的页号**，不是文件内的页号。"""
    grade = get_grade(db, gid)
    slots = _page_slots(db, grade)
    if not slots:
        raise GradeError(422, "这份作业没有可看的提交件")
    if pno < 1 or pno > len(slots):
        raise GradeError(404, f"没有第 {pno} 页（共 {len(slots)} 页）")
    slot = slots[pno - 1]
    path = slot["path"]
    if path is None or not Path(path).exists():
        raise GradeError(422, "这一页的原件不在了（可能已被删除）")
    try:
        png = pdf_adapter.render_page(str(path), int(slot["local"]), str(slot["cache_dir"]))
    except ValueError as e:
        # 适配层对越界页码抛 ValueError（负索引会被 pymupdf 当成"最后一页"，只能自己拦）
        raise GradeError(422, str(e)) from e
    return Path(png)
