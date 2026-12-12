"""Canonical names for server-published administrator events."""

OCCUPANCY_CHANGED = "occupancy.changed"
ASSISTANCE_CREATED = "assistance.created"
ASSISTANCE_UPDATED = "assistance.updated"
DEVICE_STATUS_CHANGED = "device.status_changed"
NOTIFICATION_CREATED = "notification.created"
EMERGENCY_BROADCAST_UPDATED = "emergency.broadcast_updated"
EMERGENCY_LIFECYCLE_UPDATED = "emergency.lifecycle_updated"

SCHEMA_VERSION = 1

PUBLISHED_ADMIN_EVENTS = frozenset(
    {
        OCCUPANCY_CHANGED,
        ASSISTANCE_CREATED,
        ASSISTANCE_UPDATED,
        DEVICE_STATUS_CHANGED,
        NOTIFICATION_CREATED,
        EMERGENCY_BROADCAST_UPDATED,
        EMERGENCY_LIFECYCLE_UPDATED,
    }
)
