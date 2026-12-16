"""add language to personalized_primers (DEE-63)

Personalized primers are now generated in the app's display language, so the
cache is keyed by (user_id, lesson_id, language). Existing rows were all
generated in English and get language = 'english' from the server default.

Revision ID: primers_language_001
Revises: lesson_translations_001
Create Date: 2026-12-15 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'primers_language_001'
down_revision = 'lesson_translations_001'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'personalized_primers',
        sa.Column('language', sa.Text(), nullable=False, server_default='english'),
    )
    # Widen the primary key. Every existing (user_id, lesson_id) pair is unique,
    # so it stays unique with language added.
    op.drop_constraint('personalized_primers_pkey', 'personalized_primers', type_='primary')
    op.create_primary_key(
        'personalized_primers_pkey',
        'personalized_primers',
        ['user_id', 'lesson_id', 'language'],
    )


def downgrade():
    # Non-English cache rows can't fit the narrower key; they are regenerable cache.
    op.execute("DELETE FROM personalized_primers WHERE language <> 'english'")
    op.drop_constraint('personalized_primers_pkey', 'personalized_primers', type_='primary')
    op.create_primary_key(
        'personalized_primers_pkey',
        'personalized_primers',
        ['user_id', 'lesson_id'],
    )
    op.drop_column('personalized_primers', 'language')
