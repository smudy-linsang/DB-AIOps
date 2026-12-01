"""Create the v3.0.1 capacity fixtures only in an isolated Kubernetes rehearsal."""
import os

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'dbmonitor.settings')
django.setup()

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from monitor.auth import RoleCode
from monitor.models import DatabaseConfig, Role, UserProfile


def main():
    if settings.ENVIRONMENT != 'test' or settings.DATABASES['default']['HOST'] != 'dbaiops-store-rw':
        raise SystemExit('requires the isolated HA rehearsal cluster')
    if DatabaseConfig.objects.exclude(name='__system__').exists():
        raise SystemExit('fixture target must be empty')
    target_password = os.environ['DB_MONITOR_SECRET_KEY']
    with transaction.atomic():
        for node in range(6):
            for database in range(200):
                config = DatabaseConfig(
                    name=f'HA-Lab-{node}-{database:03d}', host=f'pg-target-{node}.pg-target',
                    db_type='pgsql', port=5432, service_name=f'lab{database:03d}',
                    username='postgres', collect_interval_sec=60,
                )
                config.set_password(target_password)
                config.save()
        role = Role.objects.get(code=RoleCode.SUPER_ADMIN)
        user = User.objects.create_user('ha-uat', password=os.environ['HA_UAT_BROWSER_PASSWORD'])
        UserProfile.objects.create(user=user, role=role, all_databases=True)
    print('seeded=1200')


if __name__ == '__main__':
    main()
