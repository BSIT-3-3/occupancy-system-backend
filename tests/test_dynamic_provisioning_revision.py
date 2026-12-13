"""Development simulation accepts safe migration descendants at startup."""

from simulation.dynamic import has_provisioning_revision


def test_dynamic_provisioning_revision_guard_tracks_migration_chain():
    assert has_provisioning_revision("f4e8c2a19b67")
    assert has_provisioning_revision("c9d5e7f1a203")
    assert not has_provisioning_revision("d2a7c1e9f405")
    assert not has_provisioning_revision("unknown")
    assert not has_provisioning_revision(None)
