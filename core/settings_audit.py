from .models import SystemSettingsAuditLog


def record_settings_change(
    actor,
    category,
    target_type,
    target_id,
    changes,
    source="settings",
):
    if not changes:
        return None
    return SystemSettingsAuditLog.objects.create(
        actor=actor,
        category=category,
        target_type=target_type,
        target_id=str(target_id or ""),
        changes=changes,
        source=source,
    )
