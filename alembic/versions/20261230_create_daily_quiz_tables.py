"""create daily quiz tables

Question of the day: questions, one question per date, translations and each
user's answers.

Row level security is enabled with no policies on all four tables, so the
correct answers can only be read through the backend. It connects as the table
owner, which bypasses row level security.

Revision ID: daily_quiz_001
Revises: primers_language_001
Create Date: 2026-12-30 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'daily_quiz_001'
down_revision = 'primers_language_001'
branch_labels = None
depends_on = None

TABLES = (
    'daily_quiz_questions',
    'daily_quiz_schedule',
    'daily_quiz_translations',
    'daily_quiz_answers',
)


def upgrade():
    op.create_table(
        'daily_quiz_questions',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('key', sa.Text(), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('option_a', sa.Text(), nullable=False),
        sa.Column('option_b', sa.Text(), nullable=False),
        sa.Column('option_c', sa.Text(), nullable=False),
        sa.Column('option_d', sa.Text(), nullable=False),
        sa.Column('correct_letter', sa.String(1), nullable=False),
        sa.Column('explanation', sa.Text(), nullable=False),
        sa.Column('source', sa.Text(), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('key', name='uq_daily_quiz_questions_key'),
        sa.CheckConstraint(
            "correct_letter IN ('A', 'B', 'C', 'D')", name='ck_daily_quiz_questions_correct_letter'
        ),
    )
    op.create_table(
        'daily_quiz_schedule',
        sa.Column('quiz_date', sa.Date(), primary_key=True),
        sa.Column(
            'question_id',
            sa.BigInteger(),
            sa.ForeignKey('daily_quiz_questions.id', ondelete='RESTRICT'),
            nullable=False,
        ),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        'daily_quiz_translations',
        sa.Column(
            'question_id',
            sa.BigInteger(),
            sa.ForeignKey('daily_quiz_questions.id', ondelete='CASCADE'),
            primary_key=True,
        ),
        sa.Column('language', sa.Text(), primary_key=True),
        sa.Column('question', sa.Text(), nullable=True),
        sa.Column('option_a', sa.Text(), nullable=True),
        sa.Column('option_b', sa.Text(), nullable=True),
        sa.Column('option_c', sa.Text(), nullable=True),
        sa.Column('option_d', sa.Text(), nullable=True),
        sa.Column('explanation', sa.Text(), nullable=True),
    )
    op.create_table(
        'daily_quiz_answers',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('user_id', sa.String(128), nullable=False),
        sa.Column('quiz_date', sa.Date(), nullable=False),
        sa.Column(
            'question_id',
            sa.BigInteger(),
            sa.ForeignKey('daily_quiz_questions.id', ondelete='RESTRICT'),
            nullable=False,
        ),
        sa.Column('selected_letter', sa.String(1), nullable=False),
        sa.Column('is_correct', sa.Boolean(), nullable=False),
        sa.Column('answered_at', sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        # Also the index for every read: they all filter on user_id.
        sa.UniqueConstraint('user_id', 'quiz_date', name='uq_daily_quiz_answers_user_date'),
        sa.CheckConstraint(
            "selected_letter IN ('A', 'B', 'C', 'D')", name='ck_daily_quiz_answers_selected_letter'
        ),
    )
    for table in TABLES:
        op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')


def downgrade():
    for table in reversed(TABLES):
        op.drop_table(table)
