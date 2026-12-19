"""Join independent Sheets tracker and ATS compatibility migrations."""

revision = "20261218mg01"
down_revision = ("20261218ac01", "20261218st01")
branch_labels = None
depends_on = None


def upgrade():
    # Each parent owns disjoint schema changes; existing rows remain untouched.
    pass


def downgrade():
    # Parent downgrades retain their own data-loss refusal checks.
    pass
