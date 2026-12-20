"""Join contact proposal and Sheets tracker migration branches into one head."""

revision = "20261219mh01"
down_revision = ("20261218dr01", "20261218mg01")
branch_labels = None
depends_on = None


def upgrade():
    # Each parent owns disjoint schema changes; existing rows remain untouched.
    pass


def downgrade():
    # Parent downgrades retain their own data-loss refusal checks.
    pass
