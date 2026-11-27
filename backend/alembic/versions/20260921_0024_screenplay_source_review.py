"""记录原文与剧本的剧情复核签名，存量剧本需重新确认后进入生产。"""

import sqlalchemy as sa
from alembic import op

revision = "20260921_0024_screenplay_source_review"
down_revision = "20260915_0023_drop_chapter_redundant_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("screenplay")}
    if "source_review_signature" not in columns:
        op.add_column("screenplay", sa.Column(
            "source_review_signature", sa.Text(), nullable=False, server_default="",
        ))


def downgrade() -> None:
    with op.batch_alter_table("screenplay") as batch:
        batch.drop_column("source_review_signature")
