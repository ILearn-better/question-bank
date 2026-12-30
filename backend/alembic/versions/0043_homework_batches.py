"""分批交作业：一节课可以有多份「本次作业」，且作业原件归属到具体那一份

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-02

**要解决的事**（用户 2026-12-02 提的需求）：

    「学生交作业有可能分批交，目前需要将交作业改为添加『本次作业』，
      每一次交的作业有其对应的批改，如果将该次作业删除，其对应的继续批改
      一起删除。同时继续批改也要能独立被删除。」

以前的模型是「一节课一条作业」（`homeworks.lesson_id` 唯一），老师只能记一次。
现在一节课可以记多次：

  · **去掉 `uq_homeworks_lesson` 唯一约束**，同一 `lesson_id` 允许多行；
    另建普通索引 `idx_homeworks_lesson(lesson_id, id)` 供按课查。
  · **`lesson_files.homework_id`**：这份原件是哪一次交上来的。
    以前原件只挂课时，一节课多份作业时分不清哪张照片属于哪一次；
    加这一列后「本次作业」带着自己的原件，删某次作业也只收走它自己的文件。
    老数据（role='homework' 且该课有作业记录）回填到那唯一一条作业上 ——
    旧模型本来就是一节一条，所以回填不会歧义；没有作业记录的原件留 NULL
    （界面上仍可看到，只是不归属某一次）。

为什么不是纯 `add_column`：去掉唯一约束在 SQLite 只能重建表，所以
`homeworks` 走 batch 模式；`lesson_files` 加带外键的列同样走 batch
（与 0014 加 `notes.folder_id` 同一套写法）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0043"
down_revision: Union[str, None] = "0042"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1) homeworks：去掉 lesson_id 唯一约束，改普通索引
    with op.batch_alter_table("homeworks", recreate="always") as batch:
        batch.drop_constraint("uq_homeworks_lesson", type_="unique")
        batch.create_index("idx_homeworks_lesson", ["lesson_id", "id"])

    # 2) lesson_files：原件归属到某一次作业
    #    外键必须起名字 —— batch 模式靠名字重建约束（见 0014 的注释）。
    with op.batch_alter_table("lesson_files") as batch:
        batch.add_column(sa.Column(
            "homework_id", sa.Integer(),
            sa.ForeignKey("homeworks.id", ondelete="SET NULL",
                          name="fk_lesson_files_homework"),
        ))
        batch.create_index("idx_lesson_files_homework", ["homework_id"])

    # 3) 老数据回填：旧模型一节课最多一条作业，该课的作业原件就是这一份的
    op.execute(sa.text(
        "UPDATE lesson_files "
        "SET homework_id = (SELECT h.id FROM homeworks h "
        "                   WHERE h.lesson_id = lesson_files.lesson_id LIMIT 1) "
        "WHERE role = 'homework' AND homework_id IS NULL"
    ))


def downgrade() -> None:
    # 回退是**有损**的：多份作业没法塞回「一节一条」。这里只做结构回退：
    # 若同一 lesson_id 已有多行，保留最早那条（id 最小），其余行随 downgrade 删除；
    # 原件上的 homework_id 列丢掉（原件本身不删）。
    op.execute(sa.text(
        "DELETE FROM homeworks WHERE id NOT IN ("
        "  SELECT MIN(id) FROM homeworks GROUP BY lesson_id"
        ")"
    ))
    with op.batch_alter_table("lesson_files") as batch:
        batch.drop_index("idx_lesson_files_homework")
        batch.drop_column("homework_id")
    with op.batch_alter_table("homeworks", recreate="always") as batch:
        batch.drop_index("idx_homeworks_lesson")
        batch.create_unique_constraint("uq_homeworks_lesson", ["lesson_id"])
