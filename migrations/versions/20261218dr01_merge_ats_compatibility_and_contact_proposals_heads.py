"""Join independent ATS compatibility and contact proposal migrations."""

revision = "20261218dr01"
down_revision = ("20261218ac01", "20261218cp01")
branch_labels = None
depends_on = None


def upgrade():
    # Parent migrations own their disjoint schema changes; existing rows remain untouched.
    pass


def downgrade():
    # Parent downgrades retain their data-loss refusal checks.
    pass
