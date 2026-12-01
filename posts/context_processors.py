from .backup import backup_health
from .models import LinkedInConnection


def connection(request):
    return {"linkedin": LinkedInConnection.current(), "backups": backup_health()}
