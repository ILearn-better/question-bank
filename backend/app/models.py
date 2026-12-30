# -*- coding: utf-8 -*-
"""数据模型（SQLAlchemy 2.0）。

约定（对应开发文档 §5.2）：
  - 时间统一存 TEXT，本地时间字符串，与既有数据保持同构
  - 所有「层级根实体」带 owner_id（自用固定 1）——现在加一列成本为零，
    将来做多租户时不必全库改表（详见文档 §12.1 第 1 条）
  - M0 共享内核：Curriculum / Node / Resource
  - M1 题库：Document / Question / QuestionNode
  - M2 学生：Student / StudentCurriculum / AbilityDim / AbilityScore / Feedback
  - M3 课表：Lesson（枢纽实体：student_id + node_ids + amount 串起三大模块）
"""
from datetime import datetime

from sqlalchemy import (
    ForeignKey,
    Index,
    Integer,
    REAL,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .config import OWNER_ID

NOW = text("(datetime('now','localtime'))")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Base(DeclarativeBase):
    pass


# ============================================================
# M0 共享内核
# ============================================================
class Curriculum(Base):
    """体系：多体系是一等公民，新增体系 = 插数据，不改代码。"""

    __tablename__ = "curricula"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    code: Mapped[str] = mapped_column(String, nullable=False, unique=True)   # dse-math
    name: Mapped[str] = mapped_column(String, nullable=False)                # DSE 数学
    region: Mapped[str | None] = mapped_column(String)                       # HK / UK / CN
    stage: Mapped[str | None] = mapped_column(String)                        # junior / senior / exam
    subject: Mapped[str] = mapped_column(String, nullable=False, default="math", server_default="math")
    color: Mapped[str | None] = mapped_column(String)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    nodes: Mapped[list["Node"]] = relationship(
        back_populates="curriculum", cascade="all, delete", passive_deletes=True
    )


class Node(Base):
    """知识点树节点。level：1 模块/章 2 节 3 知识点 4 考点（体系本身由 curricula 承载）。"""

    __tablename__ = "nodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    curriculum_id: Mapped[int] = mapped_column(
        ForeignKey("curricula.id", ondelete="CASCADE"), nullable=False
    )
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String, nullable=False)
    level: Mapped[int] = mapped_column(Integer, nullable=False)
    code: Mapped[str | None] = mapped_column(String)      # 官方大纲编号，如 '2.3'
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    curriculum: Mapped["Curriculum"] = relationship(back_populates="nodes")
    children: Mapped[list["Node"]] = relationship(
        back_populates="parent", cascade="all, delete", passive_deletes=True
    )
    parent: Mapped["Node | None"] = relationship(back_populates="children", remote_side=[id])

    __table_args__ = (
        Index("idx_nodes_curr", "curriculum_id", "level"),
        Index("idx_nodes_parent", "parent_id"),
    )


class Resource(Base):
    """教材 / 资料归档。"""

    __tablename__ = "resources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id"))
    node_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id"))
    title: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)   # textbook/exam_paper/worksheet/note/syllabus
    file_path: Mapped[str | None] = mapped_column(Text)         # 相对 DATA_DIR
    doc_id: Mapped[str | None] = mapped_column(String)          # 复用 documents 表
    file_size: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_res_curr_kind", "curriculum_id", "kind"),)


# ============================================================
# M1 教材 / 题库
# ============================================================
class Document(Base):
    """上传的试卷原件与解析出的内容块（沿用既有表结构）。

    preview_pdf / preview_error 是为「Word 也能在页面上画框选区」加的：
    Word 上传后由本机 Word 导出一份 PDF 作为页面视图的数据源，
    两份信息都入库，而不是靠猜文件在不在 ——
      preview_pdf   有值 = 转换成功，页面视图可用（存相对 DATA_DIR 的路径）
      preview_error 有值 = 转换失败的原因，直接显示给用户，并避免每次请求都重试
    """

    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    filename: Mapped[str | None] = mapped_column(String)
    filetype: Mapped[str | None] = mapped_column(String)
    block_count: Mapped[int | None] = mapped_column(Integer)
    blocks: Mapped[str | None] = mapped_column(Text)            # JSON 数组
    created_at: Mapped[str | None] = mapped_column(Text)
    file_path: Mapped[str | None] = mapped_column(Text)         # 相对 DATA_DIR
    scanned: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    preview_pdf: Mapped[str | None] = mapped_column(Text)       # Word 转出的 PDF（相对 DATA_DIR）
    preview_error: Mapped[str | None] = mapped_column(Text)     # 转换失败原因
    preview_pages: Mapped[int | None] = mapped_column(Integer)  # 转换时的页数（列表展示用）


class Question(Base):
    """题目。knowledge_points(JSON) 为兼容旧数据保留，新关系走 question_nodes。

    tags 是自由标签（JSON 数组），存字符串而不建表的原因：标签是「随手打的分类」，
    没有层级、没有权重，出卷筛选只按「任一命中」。等哪天要做重命名/合并/统计，
    再升级成表也不迟（数据迁移很简单）。
    """

    __tablename__ = "questions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    document_id: Mapped[str | None] = mapped_column(String)
    doc_filename: Mapped[str | None] = mapped_column(String)
    start_block: Mapped[int] = mapped_column(Integer, default=-1, server_default="-1")
    end_block: Mapped[int] = mapped_column(Integer, default=-1, server_default="-1")
    content: Mapped[str | None] = mapped_column(Text)
    qtype: Mapped[str | None] = mapped_column(String)
    difficulty: Mapped[str | None] = mapped_column(String)
    knowledge_points: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    answer: Mapped[str | None] = mapped_column(Text)
    analysis: Mapped[str | None] = mapped_column(Text)
    image: Mapped[str] = mapped_column(Text, default="", server_default="")
    answer_image: Mapped[str] = mapped_column(Text, default="", server_default="")
    # 题干补充配图 —— 题干里那幅「如图」的图，单独框出来的一张。
    # 与 image 不是一回事：image 是**整道题**的原貌截图（含全部文字），
    # 出卷选「图片」形态时印的是它，框出来的这幅图自然也在里面；
    # 而选「文本」形态时 image 整张都不印，题里的图就只能靠这一列补上。
    # 所以两列必须分开存，出卷时按形态取用（见 services/paper_export.py）。
    figure_image: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str | None] = mapped_column(Text)
    # —— 新增（M1 多体系化）——
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id"))
    node_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id"))   # 主知识点
    source: Mapped[str | None] = mapped_column(String)                    # '2024 DSE Paper 1'
    year: Mapped[int | None] = mapped_column(Integer)
    usage_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_used_at: Mapped[str | None] = mapped_column(Text)
    stem_format: Mapped[str] = mapped_column(String, default="text", server_default="text")
    tags: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    # 每题分值。可空是刻意的：老数据没有分值，出卷时按「不标分值」处理，
    # 绝不拿 0 或某个默认值去填 —— 印错分数的试卷比不印分数严重得多。
    score: Mapped[float | None] = mapped_column(REAL)
    # 出卷时这一题优先印哪种形态。录题时「原貌图」和「识别文本」常常同时在，
    # 到底印哪个是老师对**这一题**的判断（公式题印文本更清楚、图形题只能印图），
    # 替他定就是印错。所以每题存一个偏好，出卷时还能整卷统一覆盖。
    #   auto  —— 有文本用文本，没文本用图（默认；也兼容老数据）
    #   text  —— 强制用文本（没有文本时自动退回图，不印空白题）
    #   image —— 强制用图（没有图时自动退回文本）
    render_prefer: Mapped[str] = mapped_column(String, default="auto", server_default="auto")
    # ---------------- 题目在磁盘上的那一份（迁移 0040）
    # 题干/答案/解析/配图这些**内容**可以来自 vault 里的一个 .md 文件：
    # 老师在 Obsidian 里改完保存，扫描时同步进库（见 services/vault.py）。
    #
    #   md_path —— 相对 vault 根的 posix 路径，例如 "题库/初一几何/三棱柱形礼盒.md"。
    #              **NULL 表示这道题不来自 md**（网页录的、批量识别的都算），
    #              不是空串 —— 唯一索引要靠 NULL 才能「多个不同时冲突」。
    #   md_hash —— 上次同步时那个文件的内容指纹（sha256 前 16 位）。
    #              只用来回答「文件变过没有」，避免每次同步都刷新 updated_at。
    #
    # 为什么身份是路径而不是文件名：Obsidian 里重命名笔记是常事，
    # 但重命名会**移动文件**，路径跟着变 —— 所以认出「还是那道题」靠的是
    # 文件里的 `shike_id`，md_path 只是「上次它在哪」，用来发现「被挪走了」。
    md_path: Mapped[str | None] = mapped_column(Text)
    md_hash: Mapped[str | None] = mapped_column(String(16))
    # ---------------- 正文住在某篇讲义里（迁移 0041）
    # `note_path` —— 这道题出自哪份**讲义 md**（`shike: lecture`），相对 vault 根。
    # 和 `md_path` 是互斥的两件事，不能混：
    #   md_path   一整个文件就是这一道题（`题库/` 下），所以能唯一索引
    #   note_path 一份讲义里躺着好几道题（同一篇 `## 题目` 小节），**不能**唯一索引
    # 为什么还要单独一列、而不是共用 md_path：唯一索引会把「一文件多题」判成冲突；
    # 而且两者「谁是真源」的处理相反 —— md_path 可以整篇重写，note_path 只能改那一块。
    note_path: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        Index("idx_questions_curr", "curriculum_id", "node_id"),
        # 一个 md 文件只能对应一道题。partial：NULL（不来自 md）不参与唯一性判定。
        Index("uq_questions_md_path", "md_path", unique=True,
              sqlite_where=text("md_path IS NOT NULL")),
    )


class QuestionNode(Base):
    """题目 ↔ 知识点 多对多。weight：主考点 1.0 / 涉及 0.5，用于掌握度加权。"""

    __tablename__ = "question_nodes"

    question_id: Mapped[str] = mapped_column(
        ForeignKey("questions.id", ondelete="CASCADE"), primary_key=True
    )
    node_id: Mapped[int] = mapped_column(
        ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True
    )
    weight: Mapped[float] = mapped_column(REAL, default=1.0, server_default="1.0")

    __table_args__ = (Index("idx_qn_node", "node_id"),)


class BatchJob(Base):
    """批量入库任务：一次提交的一批题块，共用一次并行识别。

    ⚠️ 为什么待审条目单独一张表，而不是给 questions 加个 status 字段：
        - questions 的语义保持纯粹（「已确认可用的题」），出卷 / 作业 / 反馈 /
          笔记插题这些下游一行都不用改；
        - 驳回的、识别失败的脏数据**永远进不了题库**；
        - 批量导入中途失败只影响这张表，不会在 questions 里留下半截题目。
      也就是说「待审」只是批量导入这条入口的中间状态，不是题目的必经状态。

    ⚠️ 为什么叫 batch 而不是 import：`import` 是 Python 关键字，
       表名/模块名带上它，写 `from app.services import import_xxx` 时处处别扭。
    """

    __tablename__ = "batch_jobs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    # queued 刚建好 / running 识别中 / done 全部完成 / partial 有失败 / failed 一条没成
    status: Mapped[str] = mapped_column(String, default="queued", server_default="queued")
    total: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    done: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    failed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 整批指定的体系。**刻意不让模型判体系** —— 一份卷子一套体系，
    # 模型判错的代价是整批错到出卷，而老师选一次的成本是零。
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id"))
    document_id: Mapped[str | None] = mapped_column(String)
    doc_filename: Mapped[str | None] = mapped_column(String)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[str | None] = mapped_column(Text)

    # ---- AI 整页识别模式（2026-10-08 实验，迁移 0023）----
    # 0 = 旧的「人工分割 → 裁块 → 逐块识别」（默认，老任务读出来就是它）
    # 1 = 「整页图 → 模型直接输出多道题 → 人工只补配图」，见 services/batch_page.py
    ai_mode: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 整页模式下要识别的页号（JSON 数组，如 [1,2,3]）；块模式为 NULL
    # （那时要识别什么在提交前就由题块定好了，不需要这里再记一份）。
    pages: Mapped[str | None] = mapped_column(Text)

    items: Mapped[list["BatchItem"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="BatchItem.seq"
    )


class BatchItem(Base):
    """待审条目：一个题块 + 模型给出的结构化结果。"""

    __tablename__ = "batch_items"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("batch_jobs.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    document_id: Mapped[str | None] = mapped_column(String)
    doc_filename: Mapped[str | None] = mapped_column(String)
    page_no: Mapped[int | None] = mapped_column(Integer)
    region: Mapped[str | None] = mapped_column(Text)          # JSON [x0,y0,x1,y1]，PDF 点坐标
    image: Mapped[str] = mapped_column(Text, default="", server_default="")   # 原貌图 URL

    # ---- 题干配图（「如图」那张图）----
    # 为什么要单独一套：整块原貌图里当然有图，但**出卷走文本形态时原貌图整张都用不上**，
    # 题里的图就丢了。所以让模型先判断「这题要不要图」，再由老师框选出那一幅存下来。
    #
    # needs_figure 是 AI 给的初值（0/1），**待在待审页被老师改** —— 模型判图不可靠，
    # 用户点名要求「再加上人工判断逻辑」。所以这里存的是「当前结论」，
    # AI 的原话另存在 figure_note 里，页面才能显示「模型说有图，你确认了没」。
    needs_figure: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    figure_note: Mapped[str | None] = mapped_column(Text)     # 模型对这张图的描述
    figure_image: Mapped[str] = mapped_column(Text, default="", server_default="")  # 配图
    # 配图的实际框（JSON [x0,y0,x1,y1]，**归一化 0~1000**，原点是整页左上角）。
    # 存在的意义有两个：
    #   ① 老师要改这张图时，框选弹窗能**预填**这个框 —— 只需拖动一边微调，
    #      而不是对着整页重新框一遍（自动配图的价值一大半在这里）；
    #   ② 出问题时能看出「当时是按哪个框裁的」（模型估的 / 吸附到几何候选的）。
    # 与 region 的区别：region 是**块模式**里那个题块的位置（点坐标），语义不同，故单独一列。
    figure_box: Mapped[str | None] = mapped_column(Text)

    # ---- 模型给的那几列。列名与 questions 对齐，通过时直接搬过去 ----
    content: Mapped[str | None] = mapped_column(Text)
    qtype: Mapped[str | None] = mapped_column(String)
    difficulty: Mapped[str | None] = mapped_column(String)
    # 模型给的是**名字**（自由文本），不是 node_id：它不可能知道我们的节点 id。
    # 落库时在所选体系的知识树里做模糊匹配填 node_id，匹配不上就只留名字。
    knowledge_point: Mapped[str | None] = mapped_column(String)
    node_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id"))
    tags: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    confidence: Mapped[str | None] = mapped_column(String)     # high | medium | low
    note: Mapped[str | None] = mapped_column(Text)             # 模型自述的不确定点

    # ---- 答案与解析（0035 加）----
    # 空串 = **本页没有**这道题的答案/解析，这是正常情况不是失败：
    # 题目卷答案另成册、或者解析印在下一页（那半页由下一页识别另行给出）。
    # 所以别拿「空」判断识别是否出问题 —— 判断失败的标记在 flags 里。
    answer: Mapped[str] = mapped_column(Text, default="", server_default="")
    analysis: Mapped[str] = mapped_column(Text, default="", server_default="")

    # 后端校验留下的痕迹。JSON 数组，例如 ["qtype_fallback","json_repaired"]。
    # 有它才能让审核页把「模型自己拿的主意」标出来 —— 没标的话老师看不出来
    # 这个「解答题」是模型判断的，还是枚举不合法被后端兜的。
    flags: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    raw: Mapped[str | None] = mapped_column(Text)              # 模型原始返回（截断），排查用
    status: Mapped[str] = mapped_column(String, default="pending", server_default="pending")
    question_id: Mapped[str | None] = mapped_column(String)     # 通过后指向生成的题目
    error: Mapped[str | None] = mapped_column(Text)             # 单条失败原因
    created_at: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[str | None] = mapped_column(Text)

    job: Mapped["BatchJob"] = relationship(back_populates="items")

    __table_args__ = (Index("idx_batch_items_job", "job_id", "status"),)


# ============================================================
# M2 学生管理
# ============================================================
class Student(Base):
    __tablename__ = "students"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    name: Mapped[str] = mapped_column(String, nullable=False)
    nickname: Mapped[str | None] = mapped_column(String)
    grade: Mapped[str | None] = mapped_column(String)          # '中三' / 'Year 11' / '高一'
    school: Mapped[str | None] = mapped_column(String)
    contact: Mapped[str | None] = mapped_column(String)
    parent_contact: Mapped[str | None] = mapped_column(String)  # 敏感，导出时脱敏
    hourly_rate: Mapped[float | None] = mapped_column(REAL)     # 默认单价，实际以 Lesson 快照为准
    rate_unit: Mapped[str] = mapped_column(String, default="hour", server_default="hour")
    status: Mapped[str] = mapped_column(String, default="active", server_default="active")
    started_at: Mapped[str | None] = mapped_column(String)
    ended_at: Mapped[str | None] = mapped_column(String)
    remark: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    curricula: Mapped[list["StudentCurriculum"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    lessons: Mapped[list["Lesson"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("idx_students_status", "status"),)


class StudentCurriculum(Base):
    """学生 ↔ 体系（一个学生可同时学 DSE + 国内课程）。"""

    __tablename__ = "student_curricula"

    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), primary_key=True
    )
    curriculum_id: Mapped[int] = mapped_column(
        ForeignKey("curricula.id", ondelete="CASCADE"), primary_key=True
    )
    is_primary: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    student: Mapped["Student"] = relationship(back_populates="curricula")
    curriculum: Mapped["Curriculum"] = relationship()


class AbilityDim(Base):
    """能力维度（老师自定义，家长报告雷达图的内容骨架，不依赖题库）。"""

    __tablename__ = "ability_dims"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    name: Mapped[str] = mapped_column(String, nullable=False)
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id"))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    active: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class AbilityScore(Base):
    """能力评分（1-5，老师主观打分）。"""

    __tablename__ = "ability_scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    dim_id: Mapped[int] = mapped_column(ForeignKey("ability_dims.id"), nullable=False)
    lesson_id: Mapped[int | None] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"))
    period: Mapped[str | None] = mapped_column(String)      # 或按阶段 '2026-09'
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    dim: Mapped["AbilityDim"] = relationship()

    __table_args__ = (Index("idx_abscore_student", "student_id", "dim_id"),)


# ============================================================
# M3 课表 / 课时费
# ============================================================
class Lesson(Base):
    """课时记录 —— 连接三大模块的枢纽。

    student_id → M2 学生；node_ids → M1 知识点；rate/amount → 计费。
    ⚠️ rate 是「单价快照」：学生后来涨价，不改历史课时的金额。
    """

    __tablename__ = "lessons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id"))
    start_at: Mapped[str] = mapped_column(String, nullable=False)     # '2026-09-20T19:00'
    duration_min: Mapped[int] = mapped_column(Integer, nullable=False, default=60, server_default="60")
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="scheduled", server_default="scheduled"
    )  # scheduled/done/cancelled/leave/makeup/moved
    mode: Mapped[str | None] = mapped_column(String)                  # online/offline
    location: Mapped[str | None] = mapped_column(String)
    rate: Mapped[float | None] = mapped_column(REAL)                  # 单价快照
    billable: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    amount: Mapped[float | None] = mapped_column(REAL)                # 应计金额快照
    topic: Mapped[str | None] = mapped_column(String)
    node_ids: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")  # JSON 数组
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    student: Mapped["Student"] = relationship(back_populates="lessons")
    feedback: Mapped["Feedback | None"] = relationship(
        back_populates="lesson", cascade="all, delete-orphan", uselist=False
    )

    __table_args__ = (
        Index("idx_lessons_student_time", "student_id", "start_at"),
        Index("idx_lessons_time", "start_at"),
    )


class Feedback(Base):
    """课后反馈（一节一条，五段式）。"""

    __tablename__ = "feedbacks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    lesson_id: Mapped[int] = mapped_column(
        ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    course_content: Mapped[str] = mapped_column(Text, default="", server_default="")  # 课程内容（本次讲了什么）
    performance: Mapped[str | None] = mapped_column(Text)   # 课堂表现
    problems: Mapped[str | None] = mapped_column(Text)      # 存在问题
    homework: Mapped[str | None] = mapped_column(Text)      # 作业布置
    next_plan: Mapped[str | None] = mapped_column(Text)     # 下次安排
    # 整篇正文：按润色模板整理成文的成品（可直接发给家长）。
    # 上面五个字段是老师随手写的**原料**，这里是**成品** —— 两者并存，导出时二选一。
    # 之所以单独存一列而不是让 AI 把长文拆回几个字段：那些栏目标题
    # （【易错内容】【作业预计时长】…）根本塞不进「五段」这个形状里。
    doc: Mapped[str] = mapped_column(Text, default="", server_default="")
    rating: Mapped[int | None] = mapped_column(Integer)     # 1-5 综合状态
    share_to_parent: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 配图：URL 的 JSON 数组。存 JSON 而不是建关联表 —— 和 notes.ink / questions.tags
    # 同一套路数：图片没有额外属性、也不参与查询，只是跟着主体一起取出来渲染。
    images: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    lesson: Mapped["Lesson"] = relationship(back_populates="feedback")

    __table_args__ = (
        UniqueConstraint("lesson_id", name="uq_feedback_lesson"),
        Index("idx_feedbacks_student", "student_id"),
    )


class HomeworkDim(Base):
    """作业维度（与课堂的 ability_dims **分开**，用户明确要求的那一条）。

    为什么两套而不是共用一套：课堂评「这节课他表现如何」，作业评「他自己独立做题的
    质量如何」—— 前者看当场反应，后者看自主完成度，评价角度不同。共用的话两张雷达图
    会重复，也说不清变化到底来自哪边。

    默认 5 条：完成度 / 正确率 / 过程与规范 / 独立完成 / 订正与复盘（在 0013 迁移里种下）。
    跟 ability_dims 一样是老师可改可停用的 —— 教不同科目换一套维度即可。
    """

    __tablename__ = "homework_dims"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    name: Mapped[str] = mapped_column(String, nullable=False)
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id"))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    active: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class LessonSupplement(Base):
    """课后补充：老师给这个学生挑好的材料（下次上课打印给他）。

    与作业方向相反，所以是**两张表、两块并列**，不塞进 homeworks：
      · homeworks 是**收**：他交回来的 + 我对它的评价（一课一条）。
      · 这里是**发**：我准备下次给他的（一节课可以有好几批 —— 今天发 3 题，
        晚上又想加 2 题，是常态）。
    两者都挂在同一节课上，所以学生详情页那条时间轴不用另开一栏就「一目了然」。

    为什么记 status：打印发生在**下一次课**，中间隔几天。不记的话，
    「上节课我准备了点东西」和「到底给没给」就分不出来 —— 那记录就白记了。
    """

    __tablename__ = "lesson_supplements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    lesson_id: Mapped[int] = mapped_column(
        ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False
    )
    # 针对的知识点：复用题库那套「知识点一律用名字」（不是外键，认名字即可）
    focus: Mapped[str] = mapped_column(Text, default="", server_default="")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")   # 备注，可空
    status: Mapped[str] = mapped_column(String, nullable=False, default="todo", server_default="todo")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    items: Mapped[list["LessonSupplementItem"]] = relationship(
        back_populates="supplement", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (Index("idx_supplements_lesson", "lesson_id", "id"),)


class LessonSupplementItem(Base):
    """一批里面的一项：一道题 / 一篇笔记。

    `title` 是**标题快照**：题库里的题或笔记被删了之后，这条记录还得能自解释
    （显示「《因式分解巩固 8 题》（内容已删）」而不是一片空白）。
    这里存引用 id 就够 —— 它是「我当时发了什么」的日志，内容变了不影响日志的意义
    （区别于「笔记正文里插题」：那边必须连图片与文字一起快照，见 doc_to_note/notes 那条线）。
    """

    __tablename__ = "lesson_supplement_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    supplement_id: Mapped[int] = mapped_column(
        ForeignKey("lesson_supplements.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)     # question | note
    ref_id: Mapped[str] = mapped_column(String, nullable=False)   # questions.id 或 notes.id
    title: Mapped[str] = mapped_column(Text, default="", server_default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    supplement: Mapped["LessonSupplement"] = relationship(back_populates="items")

    __table_args__ = (Index("idx_supplement_items", "supplement_id", "sort_order"),)


class LessonPrep(Base):
    """课前备课（一节课一条，与反馈/作业/课后补充并列）。

    与课后补充（LessonSupplement）的区别：那边是「课后挑好、下次发给学生」，
    这边是「上课前老师自己准备这节课怎么上」—— 方向不同、内容不同，所以是两张表。
    粒度一节一条（lesson_id 唯一）：备课一节课一次，改了就是改这一份。

    note_id 是备课与笔记库**双向**联动的枢纽（可空）：
      - 从笔记库选了一篇 → 指向它（这份备课基于/引用了这篇笔记）。
      - 点「存成笔记」→ 服务端把结构化内容拼成 Markdown 写进笔记库，
        再把新/旧笔记的 id 回写到这一列。
    """

    __tablename__ = "lesson_preps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    lesson_id: Mapped[int] = mapped_column(
        ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    goal: Mapped[str] = mapped_column(Text, default="", server_default="")         # 教学目标
    key_points: Mapped[str] = mapped_column(Text, default="", server_default="")  # 重点难点
    flow: Mapped[str] = mapped_column(Text, default="", server_default="")        # 教学流程
    materials: Mapped[str] = mapped_column(Text, default="", server_default="")   # 准备材料
    note_id: Mapped[str | None] = mapped_column(String)                            # 关联/生成的笔记
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    updated_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    items: Mapped[list["LessonPrepItem"]] = relationship(
        back_populates="prep", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (
        UniqueConstraint("lesson_id", name="uq_lesson_preps_lesson"),
        Index("idx_lesson_preps_student", "student_id", "id"),
    )


class LessonPrepItem(Base):
    """备课里挑的一项材料：一道题 / 一篇笔记（这节课要用的）。

    `title` 是标题快照：内容被删后这条记录还能自解释（显示「（内容已删）」）。
    与 LessonSupplementItem 同构但独立 —— 语义不同（备课用 vs 发给学生）。
    """

    __tablename__ = "lesson_prep_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    prep_id: Mapped[int] = mapped_column(
        ForeignKey("lesson_preps.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)     # question | note
    ref_id: Mapped[str] = mapped_column(String, nullable=False)   # questions.id 或 notes.id
    title: Mapped[str] = mapped_column(Text, default="", server_default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    prep: Mapped["LessonPrep"] = relationship(back_populates="items")

    __table_args__ = (Index("idx_lesson_prep_items", "prep_id", "sort_order"),)


class Homework(Base):
    """一次「本次作业」的记录 —— 一节课可以有多条（学生可能分批交，0043）。

    为什么独立于 feedbacks：老师完全可能只记「作业没交」而先不写反馈，也可能先收了
    作业照片、隔天再写反馈、再打分 —— 挂在反馈上会把两件事互相绑死。
    ⚠️ **不再是一节一条**（0043 去掉了 `uq_homeworks_lesson`）：同一节课可以分批交多份，
       每份各自有状态/打分/原件/对应的批改。按时间顺序（id 升序）就是「第 N 次」。

    状态只有三种，而**「没布置 / 不用记」= 没有这一行**，不存一个空状态 ——
    省掉「空状态算不算分母」这种没人想得清的问题。
    missing（未交）也只记状态、**不打分**：用 0 分记会把平均值和雷达图一起带偏，
    看起来像退步，而事实可能只是那天没写。

    作业原件不在这里：复用 lesson_files（role='homework'），并通过
    `lesson_files.homework_id` 归属到具体某一次作业（0043）。
    """

    __tablename__ = "homeworks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    lesson_id: Mapped[int] = mapped_column(
        ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String, nullable=False, default="submitted", server_default="submitted")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")   # 老师的批改备注
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    updated_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (
        # 一节课可以有多份「本次作业」（0043）；按课查 + 按 id 排就是交的先后
        Index("idx_homeworks_lesson", "lesson_id", "id"),
        Index("idx_homeworks_student", "student_id", "id"),
    )


class HomeworkScore(Base):
    """作业评分（1-5，老师主观打分）。

    构造与 AbilityScore 完全对齐（student × dim × 1-5），所以雷达图、「本次 vs 上次」、
    趋势的代码可以照拄 —— 但同时它是**另一张表**，两边不可能混在一起。
    只存真正打过的分：没打分的维度就是没有行，不要存 0。
    """

    __tablename__ = "homework_scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    homework_id: Mapped[int] = mapped_column(
        ForeignKey("homeworks.id", ondelete="CASCADE"), nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    dim_id: Mapped[int] = mapped_column(ForeignKey("homework_dims.id"), nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    dim: Mapped["HomeworkDim"] = relationship()

    __table_args__ = (Index("idx_hwscore_student", "student_id", "dim_id"),)


class LessonFile(Base):
    """上课文件（讲义 / 课件 / 试卷），AI 润色时当参考资料用。

    为什么存的是**抽出来的文字**而不是「把文件发给 AI」：
      接的是 OpenAI 兼容的 /chat/completions，这是**纯文本**协议 ——
      deepseek-chat、qwen-plus 这些主流模型都不接受文件本身。所以在本机把文字抽出来，
      再把文字发出去：任何文本模型都能用，而且发出去的内容在界面上看得见。
    原件也留一份（stored）：抽失败时能换个解析器重试，也算个出处。

    status/reason 要如实记下「没抽出来」和原因 —— 一个静默失败的附件比报错更糟，
    用户会以为 AI 已经读过那份材料了。
    """

    __tablename__ = "lesson_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    lesson_id: Mapped[int] = mapped_column(
        ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String, nullable=False)      # 原始文件名（给用户看的）
    stored: Mapped[str] = mapped_column(String, default="", server_default="")   # 磁盘上的名字
    # material（上课材料：讲义/课件/试卷）/ homework（学生作业原件）
    # 作业原件走同一套上传/抽文字/归档/清理，只是角色不同；默认 material，老数据语义不变。
    # **两份清单必须互相看不见**：写反馈时看到的「上课文件」只列 material；
    # 作业那里只列 homework。否则老师会在反馈的文件列表里看到学生的作业照片，
    # 而 AI 润色也不该把作业当「参考资料」读进去（见 feedbacks 里取 materials 的地方）。
    role: Mapped[str] = mapped_column(String, nullable=False, default="material", server_default="material")
    # 作业原件归属到哪一次「本次作业」（0043）。老数据与未归属的原件为 NULL。
    # SET NULL：删某次作业时应用层会收走它的原件，兜底删到记录也不把文件行连坐掉。
    homework_id: Mapped[int | None] = mapped_column(
        ForeignKey("homeworks.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pages: Mapped[int | None] = mapped_column(Integer)
    chars: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    truncated: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String, default="ok", server_default="ok")
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    text: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_lesson_files_lesson", "lesson_id", "id"),)


# ============================================================
# M2 扩展：考试情况记录（**学生级**，不挂靠某节课）
# ============================================================
class Exam(Base):
    """一次考试的情况记录 —— 与「上课记录」并列，但**不挂在课上**。

    为什么不挂某节课：考试日期和上课日期本来就不一定对得上。
    月考是一次独立发生的事，老师想记的是「他这次考得怎么样」，
    不是「哪节课讲评了这份卷子」。挂在课上等于逼他先去找一节课，
    而这个前提往往根本不成立（那天可能压根没排课）。

    exam_date 为什么是**自由文本**而不是日期列：
      老师经常只记得「9 月中旬那次月考」「上学期期末」，精确到日既做不到、
      也没必要。所以原样存他写的字。date_key 是**尽力解析**出来的排序键
      （'2026-09-15' / '2026-09' / 空），只用来排序 —— 界面上显示的永远是原文。

    score / full_score 分开存：
      只写「85」看不出是 85/100 还是 85/150，有了满分才能算得分率、才能跨考试比较。
      两个都可以为空（有的卷子只报等级），**空就是空，绝不用 0 顶替** ——
      用 0 记会把趋势和平均值一起带偏，看起来像考砸了。

    analysis 存 JSON 快照：
      {"template_id": 3, "template_name": "考情分析（五段）",
       "sections": [{"key": "scope", "label": "考察范围", "text": "…"}, …]}
      段名（label）一起快照，是为了模板日后被改名/删掉之后，这条老记录仍然显示得出来
      —— 与备课材料的 title 快照同一个道理：记录要能自解释。

    dir_rel：这次考试的归档目录（相对 UPLOAD_DIR）。
      **第一次落文件时才确定** —— 没传过附件的考试不该在磁盘上留空目录。
      老师后来改了日期/类型，目录会跟着改名（routers/exams.py 里搬迁），
      所以它必须存在库里，不能每次由日期现推。
    """

    __tablename__ = "exams"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    exam_date: Mapped[str] = mapped_column(Text, default="", server_default="")
    date_key: Mapped[str] = mapped_column(String, default="", server_default="")
    exam_type: Mapped[str] = mapped_column(String, default="", server_default="")
    score: Mapped[float | None] = mapped_column(REAL)
    full_score: Mapped[float | None] = mapped_column(REAL)
    grade: Mapped[str] = mapped_column(String, default="", server_default="")
    analysis: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    dir_rel: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    updated_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    files: Mapped[list["ExamFile"]] = relationship(
        back_populates="exam", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("idx_exams_student", "student_id", "date_key"),)


class ExamFile(Base):
    """一次考试的试题 / 答题卡 / 其他往来材料 —— **只归档，不抽文字**。

    为什么不复用 lesson_files：那张表的 lesson_id 是 NOT NULL、指向某一节课，
    而考试本来就不挂在课上。硬塞进去只有两条路 —— 把 lesson_id 改成可空
    （动既有表，风险大），或者凭空造一节课（往库里塞假数据）。两条都不该走。
    所以独立一张表，形状只保留归档那部分（name / stored / kind / size_bytes）。

    为什么**刻意不抽文字**：试题和答题卡是拿来存档备查的 ——
    老师要的是「那次月考的卷子在这儿」，不是让 AI 读它。
    何况真读也多半是扫描件，抽出来是一片乱码，比不读更容易误导。
    所以状态一律 'archived'，如实表示「**没打算读**」，
    而不是冒充 'ok' + 0 字（那会被界面显示成「读出 0 字」，像出故障）。

    role：paper（试题）/ sheet（答题卡）/ other（其他）。
      前两个直接对应需求里的「试题与答题卡情况」—— 这两样老师是想分开找的
      （要卷子还是要他那张答题卡，动机完全不同）。
    """

    __tablename__ = "exam_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    exam_id: Mapped[int] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String, nullable=False)         # 上传时的原名
    stored: Mapped[str] = mapped_column(Text, default="", server_default="")
    role: Mapped[str] = mapped_column(String, default="other", server_default="other")
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String, default="archived", server_default="archived")
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    exam: Mapped["Exam"] = relationship(back_populates="files")

    __table_args__ = (Index("idx_exam_files_exam", "exam_id", "role"),)


class ExamAnalysisTemplate(Base):
    """考情分析模板 —— 一次分析该写**哪几段**。

    为什么是「分段」而不是一整篇范文：
      老师要的是骨架（考察范围 / 试卷难易程度 / 上课所讲内容 / 学生答题情况 /
      后期计划），每段自己写。给一整篇范文，他得先把整篇删干净再重写，反而更费事。
      sections 存 [{"key": "scope", "label": "考察范围", "hint": "这次考到哪些章节…"}, …]
      hint 是**提示语**：不写提示，段落标题下面就是一片空白，人容易写两句就停了。

    为什么存数据库而不是写死在代码里：
      不同学科、不同考试的分析角度差很多（周考盯近三周的内容覆盖，
      期中要看整册的漏洞分布），写死等于逼所有人用同一套。
    is_builtin：内置的允许改文案但不允许删 —— 删了下次启动种子又会建回来，反而迷惑。
    """

    __tablename__ = "exam_analysis_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    name: Mapped[str] = mapped_column(String, nullable=False)
    sections: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    is_builtin: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_exam_templates_owner", "owner_id", "sort_order"),)


# ============================================================
# M2 扩展：整体规划（**学生级**，一份可长可短的文档）
# ============================================================
class StudentPlan(Base):
    """这个学生的「整体规划」—— 一份文档，**学生级、不挂课**。

    需求原话（用户 2026-10-16）：
    「学生信息界面添加一下整体规划……要能够新建规划,删除规划,查看规划,修改规划。
      我会将文本或者文本文件放到规划,我点开某个规划要能够查看渲染好的文件,
      常见的 markdown、word 这些。（每个规划点开才能详细查看）」

    为什么正文是 **Markdown 文本**而不是「挂一个文件」：
      老师说「放文本**或者**文本文件」—— 两种情况都存在。若正文只是个文件路径，
      那「直接打字写规划」这条路就没有地方存了（总不能再造一个小文件）。
      所以**正文以 Markdown 存库**，Word/PDF/Markdown 文件在上传时**转成 Markdown
      灌进正文**（转换器复用 services/doc_to_note，那是「给人看」的那一套，
      标题、列表、表格都保留）。原件同时归档到学生文件夹（PlanFile），
      原件才是「一定没丢的那部分」。

    为什么每条规划**点开才看见正文**（列表只给标题 + 摘要）：
      整体规划是一份正经文档，动辄几千字。全铺在列表里，学生页会被一条规划撑满，
      往下翻找考试情况、上课记录就很难受。摘要是纯文本预览（剥掉 Markdown 标记），
      不渲染 —— 列表里渲染几十个 KaTeX 块会明显卡。

    dir_rel：这条规划的归档目录（相对 UPLOAD_DIR），**第一次落文件时才确定**。
      没传过文件的规划不该在磁盘上留空目录。改了标题 → 目录跟着改名
      （routers/plans.py 里搬迁），所以必须存在库里，不能每次由标题现推。
    """

    __tablename__ = "student_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", server_default="")
    dir_rel: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    updated_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    files: Mapped[list["PlanFile"]] = relationship(
        back_populates="plan", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("idx_student_plans_student", "student_id", "updated_at"),)


class PlanFile(Base):
    """一条规划带上的**原件**（Word / PDF / Markdown / 图片…）—— 归档备查，不重复抽文字。

    为什么正文已经转成 Markdown 了还要留原件：
      转换一定有失真（Word 里的公式只留文字形式、版面还原不了，见 doc_to_note 的说明）。
      正文是「能读的那部分」，原件是「一定没丢的那部分」—— 与笔记导入文档同一个道理。
      老师想对照原文时，点一下就能下载。

    为什么不复用 exam_files：那张表的 exam_id 是 NOT NULL、指向一次考试。
      规划不挂在考试上，硬塞要么改既有表约束，要么造一条假考试记录 —— 两条都不该走。

    kind 用 file_text.kind_for_archive（**永不为空**）：界面上总得有个东西说明
    「这是份什么文件」，空标签等于没有信息。
    """

    __tablename__ = "plan_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("student_plans.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String, nullable=False)          # 上传时的原名
    stored: Mapped[str] = mapped_column(Text, default="", server_default="")
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 这份文件有没有被转成正文（0/1）。界面上要能说清「这份只是存着，没转出文字」——
    # 不说的话，老师会以为转换悄悄失败了。
    converted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    plan: Mapped["StudentPlan"] = relationship(back_populates="files")

    __table_args__ = (Index("idx_plan_files_plan", "plan_id", "id"),)


# ============================================================
# M4 笔记（Markdown 正文 + 一层板书笔画）
# ============================================================
class NoteFolder(Base):
    """笔记目录树的节点（迁移 0014）。

    树形：体系根 → 目录… → 笔记。**不复用题库的 `nodes`**：那是官方大纲，
    学习路径定死；笔记目录是老师自己的整理习惯，要能随手拖。两者混在一棵树上，
    结果就是两边都不能动。

    两个容易写歪的地方：

      · `is_root` —— 每个体系一棵，根行承载「这棵树属于哪个体系」。
        有根行，整棵树就只有一种结构（笔记一律有父，归属沿 parent_id 往上走就能定）；
        不然「笔记属于哪个体系」会有两个来源，一处漏判就把笔记分错体系。

      · `curriculum_id` **只有根行有值**，非根行一律 NULL。它不是每行的冗余属性；
        冗余就得在移动目录时同步整棵子树，多一个能写歪的地方。

      · `is_unfiled` —— **只有「未归档」那一行是 1**。它是兜底容器：
        新建笔记没选目录时的落点、以及删掉某个分组后内容的去处。
        这个标记是显式加上去的（迁移 0015）：以前靠「curriculum_id 为空」认它，
        那个认法依赖「一级节点必然来自体系」这条前提 —— 前提一旦松动就会认错，
        而认错的后果很具体（把用户的分组当成兜底容器，或者反过来）。
        现在就直接读这个字段，不再做推断。
    """

    __tablename__ = "note_folders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id", ondelete="SET NULL"))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("note_folders.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String, nullable=False)
    is_root: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_unfiled: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (
        Index("idx_note_folders_parent", "parent_id", "sort_order"),
        Index("idx_note_folders_curriculum", "curriculum_id"),
    )


class Note(Base):
    """一页笔记：Markdown 正文 + 一层矢量笔画。

    为什么笔画存 JSON 而不渲染成 PNG 再存图片：
      橡皮、换颜色、调粗细、撤销，本质都是「把已画的线按新状态重画一遍」。
      存成位图就只能整张重来，也存不了「这条线是什么颜色多粗」。
      矢量数据本身很小（一页板书通常几十 KB），而且换窗口大小、缩放都不糊。
    坐标按内容框归一化到 0~1，所以窗口尺寸/字号变化时笔画不会跑位。
    """

    __tablename__ = "notes"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    # 所在目录（笔记目录树的节点）。可空只是**安全网**：应用层一律写值，
    # 万一目录行被别的路径删掉，笔记会退回「未归档」而不是消失。
    # 外键带名字：0014 用 batch 模式重建表（SQLite 加带约束的列只能重建），
    # 而重建时匿名约束对不上号，所以库里的名字和这里保持一致。
    folder_id: Mapped[int | None] = mapped_column(
        ForeignKey("note_folders.id", ondelete="SET NULL", name="fk_notes_folder"))
    # 同一目录里的手排顺序（拖动出来的）。拖动只改它，**不动 updated_at** ——
    # 那是「最后编辑」，把笔记拖个位置不该算改动。
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    title: Mapped[str] = mapped_column(String, nullable=False, default="未命名笔记", server_default="未命名笔记")
    content: Mapped[str] = mapped_column(Text, default="", server_default="")
    ink: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")     # 笔画数组（JSON）
    pinned: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    updated_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (
        Index("idx_notes_updated", "updated_at"),
        Index("idx_notes_folder", "folder_id"),
    )


# ============================================================
# 反馈模板与 AI 配置
# ============================================================
class FeedbackTemplate(Base):
    """课后反馈模板。

    为什么存数据库而不是写死在代码里：
      每个老师的行文习惯差很多（有的写「状态不错，配合度高」，有的写「本节掌握情况良好」），
      模板这种东西只有让用户自己改才用得上。写死等于逼所有人用同一个腔调。

    phrases：每段的快捷短语（一点即插），JSON：{"performance": [...], ...}
    seeds  ：每段的起始骨架文本，JSON：{"performance": "...", ...}，可为空
    is_builtin：内置模板，允许改文案但不允许删（删了下次种子又会建回来，反而迷惑）
    """

    __tablename__ = "feedback_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    name: Mapped[str] = mapped_column(String, nullable=False)
    phrases: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    seeds: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    is_builtin: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_fb_templates_owner", "owner_id", "sort_order"),)


class FeedbackDocTemplate(Base):
    """润色时「仿照的模板」—— 一整篇文档的格式与文风参考。

    和 FeedbackTemplate 分开建表，因为两者形状根本不同：
      · FeedbackTemplate：按四个字段分的快捷短语 + 骨架文本（**录反馈时**用）
      · FeedbackDocTemplate：一整篇成品文档的结构与语气（**AI 润色时**用，整段塞进提示词）

    为什么不把示例文档直接写死在提示词里：每个老师给家长的格式差得很远
    （有的要抬头带科目/任课老师，有的只写四段），只有让用户自己给模板才迁就得过来。
    content 里既放**结构说明**也放**脱敏示例**：光说「写得具体一点」没用，
    给一段能照着学的文字，模型的语气才对得上。
    is_builtin：内置模板允许改文案但不允许删（删了下一次种子又会建回来，反而迷惑）。
    """

    __tablename__ = "feedback_doc_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    name: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", server_default="")
    is_builtin: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_fb_doc_templates_owner", "owner_id", "sort_order"),)


class PaperTemplate(Base):
    """出卷的「卷种样式」：一套卷面长什么样，决定导出 HTML / Word / PDF 的版式。

    为什么存数据库而不是把四套写死在渲染代码里：
      高考 / 中考 / DSE / A-Level 只是**起点**。同一场考试不同年份、不同学校
      的抬头和说明都不一样，写死等于每次改一行说明都要改代码。
      存成数据后，「复制内置模板 → 改两个字段」就是一次普通的界面操作。

    形状（四个 JSON 字段，都在 services/paper_style.py 里解析）：
      paper    抬头区 —— 副标题、考试说明、注意事项逐条、姓名栏字段
      style    排版   —— 字号、行距、页边距、题间距、答题留白、题号样式
      sections 分区   —— 按题型把题目分组（"一、选择题" / "Section A"）
      sample   示例   —— 一句「这套长什么样」的说明，仅供界面上给人看

    sections 为空数组 = **不分区**，题目按用户排的顺序平铺（自定义模板的默认形态）。
    is_builtin：内置模板允许改但不允许删 —— 删了下次启动种子又会建回来，反而迷惑。
    """

    __tablename__ = "paper_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    name: Mapped[str] = mapped_column(String, nullable=False)
    code: Mapped[str] = mapped_column(String, default="", server_default="")   # 内置标识，如 gaokao
    paper: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    style: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    sections: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    sample: Mapped[str] = mapped_column(Text, default="", server_default="")
    is_builtin: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_paper_templates_owner", "owner_id", "sort_order"),)


class AiSetting(Base):
    """AI 润色的接口配置（单行，owner_id 唯一）。
    走 OpenAI 兼容的 /chat/completions 协议：DeepSeek、通义、Kimi、本地 Ollama / vLLM
    都是这个格式，所以只存 base_url + model + api_key 就能对接绝大多数服务，
    不需要为每家写一个适配器。

    ⚠️ api_key 以明文存本机数据库。这是「单机自用」形态下的取舍：
       存环境变量更安全，但那样就没法在设置页里改。因此接口面上一律**脱敏返回**
       （只回 has_key 与后 4 位），绝不把完整 key 发回浏览器。
    """

    __tablename__ = "ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True, default=OWNER_ID, server_default=str(OWNER_ID))
    base_url: Mapped[str] = mapped_column(String, default="", server_default="")
    model: Mapped[str] = mapped_column(String, default="", server_default="")
    api_key: Mapped[str] = mapped_column(Text, default="", server_default="")
    timeout: Mapped[int] = mapped_column(Integer, default=60, server_default="60")
    updated_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)


# ============================================================
# M5 作业批改（迁移 0027）
# ============================================================
class HomeworkGrade(Base):
    """一次「AI 批改」任务：一条记录 = 一份作业（可能多页、多份文件）。

    ⚠️ **为什么不在 `homeworks` 上加字段**：`homeworks` 有
    `UniqueConstraint("lesson_id")` —— **一节课只能有一条**。批改若也唯一，
    老师重批一次就 IntegrityError，而重批是常态（换了答案、改了细则、换了模型）。
    所以这里只挂一个**可空** FK：批改可以「先批了、再补记交没交」，
    `homeworks` 行不存在也能开批改。

    ⚠️ **为什么不复用 `batch_jobs` / `batch_items`**：那两张表的语义是
    「题库入库的待审中间态」，唯一出口是 `questions`。批改的产物同时落在两处
    （题库错题 + 作业记录），硬塞进去会让「题库入库」这条线莫名其妙多出一堆状态。
    只借它的**轮询形状**（total/done/failed + daemon 线程），不借表。

    ⚠️ **status 与「AI 不许给作业打分」那条边界的关系**（见 docs/学生作业上传与评分方案.md §6）：
    这张表里的东西是「逐题对错」—— 客观、有标准答案可核对；
    那 5 个**主观维度分**仍然只有老师能打，存在 `homework_scores` 里，两边不混。
    只有老师点过「确认」、status 到 done 之后，统计口径（掌握度 / 家长稿）才会读这里。
    """

    __tablename__ = "homework_grades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    lesson_id: Mapped[int] = mapped_column(
        ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False
    )
    # 可空 + SET NULL：作业记录被撤销时，批改结果本身不该跟着消失（那是另一份工作成果）
    homework_id: Mapped[int | None] = mapped_column(ForeignKey("homeworks.id", ondelete="SET NULL"))
    curriculum_id: Mapped[int | None] = mapped_column(ForeignKey("curricula.id"))

    # queued → running → reviewing → done；出错是 partial（部分题失败）/ failed（整份没起来）
    status: Mapped[str] = mapped_column(String, default="queued", server_default="queued")
    # ai = 模型自己解题后判断；key = 老师给的答案；rubric = 老师给的分步评分细则
    # 默认 ai（2026-10-21 用户点名：新建批改默认「AI 自主判定」）。
    # ⚠️ server_default 仍是 "key"：改它要给已有库来一次 batch 迁移，而它只在
    #    「有人手写 INSERT 不带这一列」时才起作用 —— ORM 插入一定带上 Python 默认值。
    answer_mode: Mapped[str] = mapped_column(String, default="ai", server_default="key")

    # ⚠️ total 是**页数**，不是题目数 —— 同 batch_jobs 踩过的坑：
    #    混着用，进度条会出现「done 3 / total 3」而列表里 11 条。
    total: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    done: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    failed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # 总分 / 满分**可空**：一期只判对错不给分。给 0 会让「没判」和「零分」混成一个东西。
    score: Mapped[float | None] = mapped_column(REAL)
    full_score: Mapped[float | None] = mapped_column(REAL)

    error: Mapped[str] = mapped_column(Text, default="", server_default="")
    # 整页不送 AI 的页号（0030），JSON 数组文本："[]" / "[2,5]"。
    # 存文本而不是另开一张表的理由见迁移 0030：它永远「整份一次读写」，
    # 行数不超过页数，多一张表只多一次 join。
    skipped_pages: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    dir_rel: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    finished_at: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[str | None] = mapped_column(Text)     # 老师点「确认」的时间
    # 最后一次「保存进度」的时刻（0042，手动保存 / 每半小时自动保存）。
    # ⚠️ 它**不是**真源，是给人看的一个时间戳：判定、笔迹、框都是即时落库的，
    #    「继续批改」打开时恢复的就是服务端当前这一份。老师要知道的是
    #    「我上次到底存到几点」—— 存档列表里就显示这一行。
    progress_at: Mapped[str | None] = mapped_column(Text)

    # 「界面上显示的是哪一代逐题结果」（0038）。`detail()` 只返回这一代的题行。
    # 为什么需要两个世代并存：重批**不能**先把旧题删掉再起 AI —— 一页没批成就等于把
    # 上一次的判读连同挂在上面的批注一起抹掉，且不可回退。现在的口径是「新一轮**全部
    # 成功**才换指针并删旧代，失败就把这一轮丢掉、旧代原样保留」，所以两代必须有编号可
    # 区分。0 = 迁移前的历史数据（就是当时唯一那一代，不需要回填）。
    item_run: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    files: Mapped[list["HomeworkGradeFile"]] = relationship(
        back_populates="grade", cascade="all, delete-orphan"
    )

    __table_args__ = (
        # 一节课可以有多条（重批），所以**不加 unique**
        Index("idx_hwgrades_lesson", "lesson_id", "id"),
        Index("idx_hwgrades_student", "student_id", "id"),
    )


class HomeworkGradeFile(Base):
    """批改用到的文件：学生交的（submission）、老师的答案（answer）、评分细则（rubric）。

    提交件**直接引用 `lesson_files` 那一行**（`lesson_file_id`），不复制：
    同一张照片在磁盘上只有一份，"作业"区块和批改页看到的是同一份原件，
    删一边不会让另一边变成空壳。

    答案 / 细则一期不走独立归档：文字直接粘在 `HomeworkGrade` 的前置输入里，
    文件则借用 `lesson_files(role='homework')` 上传 —— 刻意**不给 lesson_files 加第四个 role**，
    那会让「三份清单互相看不见」这条既有断言（test_prep_files.py）跟着变。
    """

    __tablename__ = "homework_grade_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    grade_id: Mapped[int] = mapped_column(
        ForeignKey("homework_grades.id", ondelete="CASCADE"), nullable=False
    )
    lesson_file_id: Mapped[int | None] = mapped_column(
        ForeignKey("lesson_files.id", ondelete="SET NULL")
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    stored: Mapped[str] = mapped_column(Text, default="", server_default="")   # 仅 answer/rubric 自落盘时用
    # 抽出来的文字（0034）。答案/细则常常是一份 PDF / Word / Excel ——
    # 「原件」与「给模型看的文字」必须分开：stored 指向原件（老师要能点开预览），
    # 这里放抽出来的正文（喂给模型）。
    # 为什么不用 lesson_files.text：那条路要求文件挂在课时下、且会出现在「交作业」
    # 清单里 —— 一份答案 PDF 混进提交件后，下次建批改会被**默认勾上**当学生作业批。
    # 所以依据文件落在批改自己的目录里，自带一份文字。图片恒为空串（走视觉通道）。
    text: Mapped[str] = mapped_column(Text, default="", server_default="")
    role: Mapped[str] = mapped_column(String, default="submission", server_default="submission")
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pages: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    grade: Mapped["HomeworkGrade"] = relationship(back_populates="files")

    __table_args__ = (Index("idx_hwgrade_files_grade", "grade_id", "role"),)


class HomeworkGradeItem(Base):
    """一道题的批改结果 —— **AI 初稿，老师核对后才算数**（看 status）。

    三条设计要点（都是踩过或调研出来的）：

    1. `ungradable` 是**一等 verdict**，不是错误分支（识别不清 / 图题 / 超纲 / 没作答）。
       一旦允许它落进 `wrong`，系统就开始冤枉人了。
    2. `evidence_quote` 由 `raw` 里的 `student_steps` 逐字撑腰 ——
       服务层要**在代码里校验它是学生原文的子串**，对不上就把这条扣分作废、整题转人工。
       光在提示词里写「必须引用原文」是拦不住编造的。
    3. `transcription_version` 是为了「老师把识别错的 3 改成 8」这件事：
       改完转写文本后，旧的 evidence_quote 已经不存在了，必须让这一题的判定作废重跑 ——
       否则导出时会出现「引用了一句不存在的话」。**这是数据模型决策，越晚加越贵。**
    """

    __tablename__ = "homework_grade_items"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    grade_id: Mapped[int] = mapped_column(
        ForeignKey("homework_grades.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")        # 卷面顺序
    page_no: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    q_no: Mapped[str] = mapped_column(String, default="", server_default="")        # 卷面题号（"3" / "三.2"）
    qtype: Mapped[str | None] = mapped_column(String)                                # taxonomy.QTYPES
    stem: Mapped[str] = mapped_column(Text, default="", server_default="")
    student_answer: Mapped[str] = mapped_column(Text, default="", server_default="")
    correct_answer: Mapped[str] = mapped_column(Text, default="", server_default="")

    verdict: Mapped[str] = mapped_column(String, default="ungradable", server_default="ungradable")
    # correct / partial / wrong / blank / ungradable
    score: Mapped[float | None] = mapped_column(REAL)
    full_score: Mapped[float | None] = mapped_column(REAL)
    basis: Mapped[str] = mapped_column(Text, default="", server_default="")         # 判定依据（人话）
    # 图上读到的东西：几何要点（点/线/辅助线/记号 + 「（确定）」「（看不清）」标注）
    # 或统计图表的数表（「区间:频数」等）。
    # ⚠️ 2026-10 之前它只躺在 raw 里 —— 于是「凭图判分」的结论对老师完全不可核对，
    #    他没法判断模型说的「有直角符号」是不是真有。现在单独一列、界面上直接给出来。
    figure_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    confidence: Mapped[str] = mapped_column(String, default="low", server_default="low")
    kp_name: Mapped[str] = mapped_column(Text, default="", server_default="")
    node_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id"))
    tags: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")      # 错题标签
    error_reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    # 模型对「这一块是什么」的判断（0030）：question / header / section / footer /
    # blank / other。**只当提示用，绝不自动跳过** —— 判错一块等于丢一道题，
    # 而多问老师一句的代价是零。界面拿它在卡片上说「模型说这块像卷头，可以设不判」。
    block_kind: Mapped[str] = mapped_column(String, default="", server_default="")
    # 这一块**底部**的情况（0030）：底部被页脚占了 / 底部疑似被页切掉 / 底部有别题残字。
    # 为什么值得单列：这是「每页尾部处理不到位」缺的那条信息 —— 以前模型看到了也不说，
    # 老师只能从判定结果反推「最后一题怎么判错了」。
    tail_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    # 模型给的结构化分类标签（0031）：{"stage": 学段, "system": 体系, "kp": 知识点,
    # "exam": 考法}。JSON 文本而不是四列 —— 取值随体系变，加一个维度不该再迁移一次。
    # ⚠️ 与 `tags` 的区别：`tags` 是老师随手打的（可改、重批不覆盖），
    #    `labels` 是模型给的（只读、重批就换）。混在一起会出现「老师删了、重批又回来」。
    labels: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    flags: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")     # transcription_conflict / insufficient_evidence …
    raw: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")       # 模型原始输出（供复核与重放）
    transcription_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    status: Mapped[str] = mapped_column(String, default="pending", server_default="pending")
    question_id: Mapped[str | None] = mapped_column(ForeignKey("questions.id", ondelete="SET NULL"))
    reviewed_at: Mapped[str | None] = mapped_column(Text)
    # 这条题是哪一轮重批写进来的（0038）。同一个 grade 可以同时躺着两代：
    # 上一代（老师正在看的）与这一轮（还没批完的）。哪一代可见由 `HomeworkGrade.item_run`
    # 决定 —— 只有一个指针，读路径就不会出现「有的地方筛了、有的地方没筛」。
    # 0 = 迁移前的历史行。
    run_no: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_hwgrade_items_grade", "grade_id", "seq"),)


class HomeworkGradeMark(Base):
    """原件上的一条标注（对错号 / 圈出步骤 / 文字框）。老师复核时可以拖、可以删。

    ⚠️ 坐标一律 **0~1000 的整数**，按页归一化 —— 与 `batch_items.figure_box` 完全同制，
    前端 `viewBox="0 0 1000 1000"` 直接吃，零换算。
    **不存 PDF 点坐标**：图片是 96dpi 折点、Word 转出的 PDF 又是另一套页面尺寸，
    两套坐标混在一列里，迟早会画到纸外。

    `created_by` 区分 AI 猜的与老师放的：模型给的框只可信到「哪一带」
    （实测偏高约 1/8 页），所以界面默认允许拖动，拖动后归属改成 teacher。
    """

    __tablename__ = "homework_grade_marks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    grade_id: Mapped[int] = mapped_column(
        ForeignKey("homework_grades.id", ondelete="CASCADE"), nullable=False
    )
    # 可空：可以是整页的批注（比如页脚写一句「书写要工整」），不挂在某道题上
    item_id: Mapped[str | None] = mapped_column(
        ForeignKey("homework_grade_items.id", ondelete="CASCADE")
    )
    page_no: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    kind: Mapped[str] = mapped_column(String, default="box", server_default="box")
    # box / ellipse / check / cross / arrow / text / ink / image
    geo: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")       # [x0,y0,x1,y1]，0~1000
    points: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")    # 手绘折线，0~1000
    text: Mapped[str] = mapped_column(Text, default="", server_default="")
    # kind="image" 时老师插到卷面上的那张图，存 URL（`/api/mark-images/xxx.png`，与题干
    # `image` 同一种形态）。其他 kind 一律空串 —— 一列只服务一种用途，不借 text 复用。
    image: Mapped[str] = mapped_column(Text, default="", server_default="")
    color: Mapped[str] = mapped_column(String, default="", server_default="")
    # 笔迹粗细，**屏幕像素**（前端配 `vector-effect: non-scaling-stroke`，缩放时不变）；
    # 0 = 没指定，交给样式表（`.gmark .shape { stroke-width: 2.2 }`）。
    # ⚠️ 不能用 0 当「细」：SVG 的 stroke-width:0 会让这一笔整条消失。
    width: Mapped[float] = mapped_column(REAL, default=0.0, server_default="0")
    created_by: Mapped[str] = mapped_column(String, default="ai", server_default="ai")
    flags: Mapped[str] = mapped_column(String, default="[]", server_default="[]")     # mark_rough …
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_hwgrade_marks_grade", "grade_id", "page_no"),)


class HomeworkGradeRegion(Base):
    """**一题一区域**：老师在这页上框出「第 N 题的作答在哪」，每框单独裁切、单独调模型。

    为什么值得单开一张表（而不是继续整页一次判所有题）：

    1. **整页理解是最大的系统性误差源**。整页 4000×3000 里，单题的作答可能只有
       300×300；视觉编码器一降采样，角度符号、上下标、小数点全糊。裁出来再放大，
       等于把「有效分辨率」翻几倍 —— 不动模型、不花钱。
    2. **消掉题号错配**。题号由框索引（`seq` / `q_no`）决定，不依赖模型认学生手写的
       「第 3 题」—— 学生写串行、写漏题号都不会再判错归属。
    3. **隔离跨题污染**。上一题的字迹伸进下一题区域，是「打乱分组」的直接原因；
       框外的东西模型根本看不见，这个问题从物理上消失。

    ⚠️ **为什么不建「卷面模板」这一层实体**：一套卷的框要复用，做法是
    `PUT regions?copy_from=<同课时另一份>`，把框拷过来即可。多一层模板表意味着
    「模板 / 记录」两处都能改、还要处理「模板改了旧记录跟不跟」。
    **代价**必须写在这里：不同学生的照片会有平移/旋转，拷过来的框会偏。
    所以（a）前端画框时提示「宁大勿小」，（b）裁切时按 `REGION_PAD` 外扩，
    （c）框偏到裁掉了作答时，右栏会看到「转写为空」——老师能当场发现并修框。

    ⚠️ `box` 与标注同制：**按页归一化的 0~1000 整数**，不是像素。
    页图尺寸随渲染 dpi 变，存像素的框换个 dpi 就全错位。

    ## 一段 ≠ 一题：`seq` 是题、`seg` 是段（0029 起）

    一道题可能被页界切开（解答题跨页很常见），所以「一题」= `seq` 相同的一到多行：

        seq=1 seg=0 page=1 box=…     第 1 题的上半段
        seq=1 seg=1 page=2 box=…     第 1 题的下半段（接在上一段下面）
        seq=2 seg=0 page=2 box=…     第 2 题

    这样跨页题裁出来是**一张竖拼的图**，题号也仍然只有一个 —— 与批量录题的
    `blocks`（一段或多段合成一道题）是同一套语义，只是这里给 AI 的是一道题、
    要回来的是一条判定。旧的单选题记录 `seg` 全是 0，行为与 0028 完全一致。

    ⚠️ 为什么复用 `pdf_adapter.crop_regions` 而不是自己拼：它本来就是
    「多个区域（可跨页）竖着拼成一张 PNG」，批量录题的原貌图走的就是它；
    拼接用的是 insert_image 渲染（Pixmap.copy 贴出来是全白的，踩过）。
    """

    __tablename__ = "homework_grade_regions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    grade_id: Mapped[int] = mapped_column(
        ForeignKey("homework_grades.id", ondelete="CASCADE"), nullable=False
    )
    page_no: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # 题序号（0 起）。**同一道题的几段共用同一个 seq** —— 这是「跨页题」的表示法。
    seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 段序号（0 起）。单页题恒为 0；跨页题按页界先后 0,1,…，拼接顺序就是它。
    seg: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 卷面题号。老师填了就一定用它（不采信模型认的题号）；空着才回落到模型的 q_no。
    q_no: Mapped[str] = mapped_column(String, default="", server_default="")
    box: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")     # [x0,y0,x1,y1]，0~1000
    # 「这一段不送 AI」（0030）：卷头段、纯结构说明段（「四、解答题；共 77 分」）、
    # 重复页上的段。**不删框** —— 删了下次想恢复就得重画；这只是「别送模型」。
    skipped: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (Index("idx_hwregions_grade", "grade_id", "seq", "seg"),)


class GradeArchive(Base):
    """批改文件的**存档**：一份批改完成后落进「学生资料」里的可回看副本。

    目标流程（用户 2026-10-20）：
        上交作业 → 批改作业 → 记录归档到学生资料的「改作业」→ 点开看批改情况

    三条「为什么单独一张表」：

    ① **列表是「按学生、按日期」的，不是「按磁盘」。** 光扫目录拿不到
       「这是哪份批改、批改人是谁、关联哪节课、AI 判了几题」——
       那些都在库里，而目录只有一个文件名。
    ② **预览要能区分「可内嵌」与「只能下载」。** 这个判断按 `kind` 走，
       不能让浏览器猜后缀：`.docx` 拖进 iframe 是白屏，比给个下载按钮糟得多。
    ③ **删记录要连文件一起删。** 得有一条记录知道文件在哪 ——
       而读文件**只认这条记录里的 `rel_path`**，绝不接受客户端传路径
       （`storage.safe_join` 是唯一入口，越界一律 None）。

    ⚠️ `grade_id` 可空 + SET NULL：老师也可能把一份「线下批好的卷子」直接传进存档，
       那种没有批改任务；而批改任务被清理时，存档是**另一份工作成果**，不该跟着消失。
    ⚠️ `lesson_id` 是冗余的（能从 grade 走两步拿到）：批改没了还要能按课时找，
       而且「改作业」列表上要显示「哪节课的作业」，每次 join 两层没必要。
    """

    __tablename__ = "grade_archives"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    grade_id: Mapped[int | None] = mapped_column(
        ForeignKey("homework_grades.id", ondelete="SET NULL")
    )
    lesson_id: Mapped[int | None] = mapped_column(ForeignKey("lessons.id", ondelete="SET NULL"))

    # 存档日期（= 目录名）。与批改的 created_at 可能不同：老师可以今天把上周的卷子存进来。
    archived_on: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    name: Mapped[str] = mapped_column(String, nullable=False)                 # 老师看到的原名
    stored_name: Mapped[str] = mapped_column(String, default="", server_default="")  # 避重后的真名
    # 相对 UPLOAD_DIR 的正斜杠路径 —— 换机器、搬数据目录都不失效（同 storage.rel）
    rel_path: Mapped[str] = mapped_column(Text, default="", server_default="")
    kind: Mapped[str] = mapped_column(String, default="", server_default="")  # pdf/png/docx…
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # grade = 从批改导出（带笔迹的副本）；upload = 老师手传（线下批好的卷子、答案…）
    source: Mapped[str] = mapped_column(String, default="grade", server_default="grade")
    # 批改人。自用单机形态没有登录体系，所以是一个可改的文本，不是 FK
    # （将来接登录时把这里换成 user_id 即可，不用动别的表）。
    grader: Mapped[str] = mapped_column(String, default="", server_default="")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)

    __table_args__ = (
        Index("idx_garachive_student", "student_id", "archived_on", "id"),
        Index("idx_garachive_grade", "grade_id"),
    )


class AnswerBackfill(Base):
    """答案与解析的**补录任务**：给已经在题库里的题重读原页，先出建议再应用。

    为什么单独一张表、而不是复用 batch_jobs：
        batch_jobs 的产物是 `batch_items`（待审条目 → 通过后**新建**题目）。
        补录的产物是「修改已有题目的两列」，落点完全不同 —— 复用一张表就得让
        approve 在两套语义之间分叉，那是本模块最不需要的复杂度。

    `proposals` 直接存 JSON 字符串而不是拆成子表：它是**一次性的审阅稿**，
    只被当前这次补录读，没有跨任务查询需求（对比 batch_items 要翻历史、
    要按状态筛，才值得建表）。建议条目数上限 300，JSON 也就几百 KB。

    适用范围 / 操作对象 / 预期效果写在 services/answer_backfill.py 的模块 docstring 里，
    与前端提示文案是同一份口径。
    """

    __tablename__ = "answer_backfills"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    # queued 刚建好 / running 识别中 / done 全成 / partial 有对不上或失败 / failed 全失败
    status: Mapped[str] = mapped_column(String, default="queued", server_default="queued")
    total: Mapped[int] = mapped_column(Integer, default=0, server_default="0")     # 待补题数
    done: Mapped[int] = mapped_column(Integer, default=0, server_default="0")      # 已处理页数
    failed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")    # 识别失败的页数
    # 这次补录的范围（question_ids / document_id / only_missing / overwrite），
    # 存下来是为了「应用」时还能判断用户当初勾没勾覆盖
    scope: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    proposals: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    error: Mapped[str | None] = mapped_column(Text)
    applied_at: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    finished_at: Mapped[str | None] = mapped_column(Text)


class AutoTask(Base):
    """一份讲义「一条命令跑完全程」的任务：录入 → 检查 → 问题处理 → 入库。

    为什么单独一张表、而不是复用 batch_jobs（0037 迁移里写了同样的理由）：
        batch_jobs 只表示「一次识别」（最多 MAX_PAGES 页），而一份讲义常常 40+ 页，
        必须拆成好几个 job。老师关心的是「这份讲义怎么样了」，不是「第 2 批 job 怎么样了」。
        于是 auto_tasks : batch_jobs = 1 : N（`job_ids` 存那批 id）。

    为什么阶段放 `status` + `stage` 两个字段：
        `status` 是**判断依据**（机器读，取值封闭），`stage` 是**给人看的一句话**
        （「正在识别第 2/2 批（共 44 页）」）。把后者塞进 status 会让所有 if 都要解析字符串。

    ⚠️ 自动入库的口径是**严格**的：拿不准就留在 needs_human，绝不「先入库再说」。
       理由与 batch 模块一致 —— 错题会一路印到发给学生的卷子上，
       而「少入库一条」老师看报告就知道。
    """

    __tablename__ = "auto_tasks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, default=OWNER_ID, server_default=str(OWNER_ID))
    # queued 刚建好 / recognizing 识别中 / fixing 自动修图 / approving 入库中
    # done 全部处理完（可能仍有 needs_human）/ partial 有页失败 / failed 整体失败
    status: Mapped[str] = mapped_column(String, default="queued", server_default="queued")
    stage: Mapped[str] = mapped_column(String, default="", server_default="")
    src_filename: Mapped[str | None] = mapped_column(String)
    document_id: Mapped[str | None] = mapped_column(String)
    curriculum_id: Mapped[int | None] = mapped_column(Integer)
    # 拆批后的 batch_job id（按页序）；pages 是**全部**要处理的页号（跨 job 合并）
    job_ids: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    pages: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    total_pages: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    total_items: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    approved: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    needs_human: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    skipped: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 给 agent 读的完整报告（JSON）。落库而不是现算：需求是「事后还能查这批为什么没过」
    report: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=_now, server_default=NOW)
    finished_at: Mapped[str | None] = mapped_column(Text)
