"""批改「保存点」：半成品也要留在作业存档里，之后能接着改

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-02

**要解决的事**（用户 2026-12-02 提的需求）：

    「批改文档要支持手动保存和自动保存两种；存下来的文档可能是没批改完的
      半成品，这是允许的；之后重新打开这个半成品，要能接着上次的进度继续批改。
      自动保存每半小时一次。半成品就存在作业存档里，作为正式作业 ——
      所以在作业存档处直接加「继续批改」入口，而不是另设草稿区。」

## 为什么只加一列

这份需求听起来像要一张「草稿表」，其实**一条 `homework_grades` 行本来就是一
份半成品**：判定、笔迹、框、跳过页全都即时落库，状态停在 `reviewing` 就是
「批完了待核对」、`partial` 是「有些页没批出来」。所以「半成品」不是新东西，
不需要另存一份正文 —— 另存一份就成了两份真源，谁最后写谁赢，而老师看不出
哪份是对的（0041 的讲义那边刚踩过同一个坑）。

真正缺的只有一件事：**「我上次存到几点」**。老师从存档列表点「继续批改」
时要能看到这个时间，才敢相信点进去的是自己刚才那份。所以只加一个时间戳列。

## 谁能出现在「继续批改」里

    running / reviewing / partial  → 一定算（有结果没核对，或者正在跑）
    queued                         → **只有真有人动过才算**（画过线 / 框 / 笔迹，
                                     或者登记过保存点）。判据写在
                                     `grade_store.unfinished_of_student`，
                                     不在 SQL 之外的地方再抄一份。
    done / failed                  → 不算：一个已经确认、一个整份没批成

`queued` 那一条是必须的：真实库里躺着一批「建档了但没开批、什么都没画」的记录
（调试时留下的，33 条）。把它们当半成品列出来，老师打开学生页会看到一整屏
「未完成」，而里面一件事都没干过。

## 老数据怎么兼容

    nullable，迁移前每一行都是「没登记过保存点」，正好是事实：老的批改记录
    要么已经确认，要么是上面那批空壳。没有数据搬动，纯 add_column，
    与 0033 / 0038 / 0039 / 0040 / 0041 同一套写法。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0042"
down_revision: Union[str, None] = "0041"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("homework_grades", sa.Column("progress_at", sa.Text(), nullable=True))


def downgrade() -> None:
    # 有损：丢掉的是「上次保存到几点」。批改内容一个字都不动 ——
    # 它本来就全在别的列里，这一列只是给人看的时间戳。
    op.drop_column("homework_grades", "progress_at")
