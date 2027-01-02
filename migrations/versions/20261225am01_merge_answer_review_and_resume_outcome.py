"""Merge the per-application answer review head with main's migration head.

main's head 20261224jd01 already descends from 20261224ro01.

Revision ID: 20261225am01
Revises: 20261224aa01, 20261224jd01
"""

revision = "20261225am01"
down_revision = ("20261224aa01", "20261224jd01")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
