# Render Kubernetes resources as a JSON List so no Helm plugins are needed.
import argparse
import copy
import json
import re

REDIS_IMAGE = 'redis:7-alpine@sha256:6ab0b6e7381779332f97b8ca76193e45b0756f38d4c0dcda72dbb3c32061ab99'
NODES = 'kubernetes.io/hostname'


def object_(kind, name, spec, api='v1'):
    return dict(apiVersion=api, kind=kind, metadata={'name': name}, spec=spec)


def spread(label, value):
    return [{
        'maxSkew': 1, 'topologyKey': NODES, 'whenUnsatisfiable': 'DoNotSchedule',
        'nodeTaintsPolicy': 'Honor',
        'labelSelector': {'matchLabels': {label: value}},
    }]


def secret_env(name, secret, key):
    return {'name': name, 'valueFrom': {'secretKeyRef': {'name': secret, 'key': key}}}


def service(name, ports, *, headless=False):
    options = {
        'selector': {'app': name},
        'ports': [{'name': label, 'port': port, 'targetPort': port} for label, port in ports],
    }
    if headless:
        options.update(clusterIP='None', publishNotReadyAddresses=True)
    return object_('Service', name, options)


def disruption(name, selector, min_available):
    return object_('PodDisruptionBudget', name, {
        'minAvailable': min_available, 'selector': {'matchLabels': selector},
    }, 'policy/v1')


def redis_store(storage_class, cluster_domain):
    # Config REWRITE (also sent by Sentinel on role changes) persists the elected
    # role in the same PVC as the AOF. Each process owns its own configuration.
    redis_start = """set -eu
umask 077
case "$REDIS_PASSWORD" in ''|*[!a-zA-Z0-9_-]*) exit 1;; esac
domain="redis.$POD_NAMESPACE.svc.$CLUSTER_DOMAIN"
cfg=/data/redis.conf
if [ ! -s "$cfg" ]; then
  cat >"$cfg.tmp" <<EOF
bind 0.0.0.0
protected-mode yes
port 6379
dir /data
appendonly yes
appendfsync everysec
requirepass $REDIS_PASSWORD
masterauth $REDIS_PASSWORD
min-replicas-to-write 1
min-replicas-max-lag 5
replica-announce-ip $HOSTNAME.$domain
replica-announce-port 6379
EOF
  case "$HOSTNAME" in redis-0) ;; *) echo "replicaof redis-0.$domain 6379" >>"$cfg.tmp";; esac
  mv "$cfg.tmp" "$cfg"
fi
exec redis-server "$cfg"
"""
    sentinel_start = """set -eu
umask 077
case "$REDIS_PASSWORD$REDIS_SENTINEL_PASSWORD" in ''|*[!a-zA-Z0-9_-]*) exit 1;; esac
domain="redis.$POD_NAMESPACE.svc.$CLUSTER_DOMAIN"
cfg=/data/sentinel.conf
if [ ! -s "$cfg" ]; then
  until nslookup "redis-0.$domain" >/dev/null 2>&1; do sleep 1; done
  cat >"$cfg.tmp" <<EOF
bind 0.0.0.0
protected-mode yes
port 26379
dir /data
requirepass $REDIS_SENTINEL_PASSWORD
sentinel resolve-hostnames yes
sentinel announce-hostnames yes
sentinel announce-ip $HOSTNAME.$domain
sentinel announce-port 26379
sentinel monitor dbaiops redis-0.$domain 6379 2
sentinel auth-pass dbaiops $REDIS_PASSWORD
sentinel down-after-milliseconds dbaiops 5000
sentinel failover-timeout dbaiops 30000
sentinel parallel-syncs dbaiops 1
EOF
  mv "$cfg.tmp" "$cfg"
fi
exec redis-sentinel "$cfg"
"""
    containers = []
    for name, port, probe_key, runner in (
            ('database', 6379, 'REDIS_PASSWORD', redis_start),
            ('sentinel', 26379, 'REDIS_SENTINEL_PASSWORD', sentinel_start)):
        containers.append({
            'name': name, 'image': REDIS_IMAGE, 'command': ['/bin/sh', '-ec', runner],
            'env': [secret_env('REDIS_PASSWORD', 'dbaiops-platform', 'REDIS_PASSWORD'),
                    secret_env('REDIS_SENTINEL_PASSWORD', 'dbaiops-platform', 'REDIS_SENTINEL_PASSWORD'),
                    {'name': 'CLUSTER_DOMAIN', 'value': cluster_domain},
                    {'name': 'POD_NAMESPACE', 'valueFrom': {'fieldRef': {'fieldPath': 'metadata.namespace'}}}],
            'ports': [{'containerPort': port}],
            'volumeMounts': [{'name': 'storage', 'mountPath': '/data'}],
            'readinessProbe': {'exec': {'command': ['/bin/sh', '-ec',
                                 f'REDISCLI_AUTH="${probe_key}" redis-cli -p {port} PING | grep -qx PONG']},
                               'periodSeconds': 4, 'timeoutSeconds': 4, 'failureThreshold': 3},
            'resources': {'requests': {'cpu': '50m', 'memory': '50Mi'}},
            'securityContext': {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}},
        })
    selector = {'app': 'redis'}
    claim = {'accessModes': ['ReadWriteOnce'], 'resources': {'requests': {'storage': '5Gi'}}}
    if storage_class:
        claim['storageClassName'] = storage_class
    pods = {
        'serviceName': 'redis', 'replicas': 3, 'selector': {'matchLabels': selector},
        'podManagementPolicy': 'Parallel',
        'template': {'metadata': {'labels': selector}, 'spec': {
            'automountServiceAccountToken': False, 'topologySpreadConstraints': spread('app', 'redis'),
            'securityContext': {'runAsNonRoot': True, 'runAsUser': 999, 'fsGroup': 999,
                                'seccompProfile': {'type': 'RuntimeDefault'}},
            'containers': containers,
        }},
        'volumeClaimTemplates': [{'metadata': {'name': 'storage'}, 'spec': claim}],
    }
    policy = {'podSelector': {'matchLabels': selector}, 'policyTypes': ['Ingress'],
              'ingress': [{'from': [{'podSelector': {}}],
                           'ports': [{'protocol': 'TCP', 'port': port} for port in (6379, 26379)]}]}
    return [
        service('redis', [('redis', 6379), ('sentinel', 26379)], headless=True),
        object_('StatefulSet', 'redis', pods, 'apps/v1'),
        disruption('redis', selector, 2),
        object_('NetworkPolicy', 'redis-private', policy, 'networking.k8s.io/v1'),
    ]


def data(args):
    storage = {'size': args.database_size}
    if args.storage_class:
        storage['storageClass'] = args.storage_class
    connections = 100 + args.shards * (2 * args.collectors + 2 * args.sentinels + 8)
    cluster = object_('Cluster', 'dbaiops-store', {
        'instances': 3, 'imageName': args.timescale_image, 'storage': storage,
        'affinity': {'podAntiAffinityType': 'required', 'topologyKey': NODES},
        'probes': {'readiness': {'timeoutSeconds': 4}, 'liveness': {'timeoutSeconds': 4}},
        'bootstrap': {'initdb': {
            'database': 'db_monitor', 'owner': 'dbaiops',
            'postInitApplicationSQL': ['CREATE EXTENSION IF NOT EXISTS timescaledb'],
        }},
        'postgresql': {
            'shared_preload_libraries': ['timescaledb'],
            'parameters': {'max_connections': str(connections), 'max_locks_per_transaction': '128',
                           'timescaledb.telemetry_level': 'off'},
            'synchronous': {'method': 'any', 'number': 1, 'dataDurability': 'required', 'failoverQuorum': True},
        },
    }, 'postgresql.cnpg.io/v1')
    return [cluster, *redis_store(args.storage_class, args.cluster_domain)]


def backend(args, command):
    env = {
        'DJANGO_ENV': 'test' if args.rehearsal else 'production',
        'DJANGO_ALLOWED_HOSTS': args.host + ',localhost,127.0.0.1',
        'DJANGO_CSRF_TRUSTED_ORIGINS': 'https://' + args.host,
        'POSTGRES_HOST': 'dbaiops-store-rw', 'POSTGRES_DB': 'db_monitor', 'POSTGRES_USER': 'dbaiops',
        'PLATFORM_DB_SSLMODE': 'verify-full', 'PLATFORM_DB_CA_FILE': '/platform-ca/ca.crt',
        'TIMESCALEDB_ENABLED': 'True', 'TIMESCALEDB_HOST': 'dbaiops-store-rw',
        'TIMESCALEDB_NAME': 'db_monitor', 'TIMESCALEDB_USER': 'dbaiops',
        'ES_ENABLED': 'False', 'USE_REDIS_CACHE': 'True',
        'REDIS_SENTINELS': ','.join(f'redis-{i}.redis:26379' for i in range(3)),
        'MONITOR_SHARD_COUNT': str(args.shards), 'COLLECT_WORKERS': str(args.collectors),
        'MONITOR_DISPATCH_INTERVAL_SEC': '1',
        'SENTINEL_WORKERS': str(args.sentinels), 'TIMESCALEDB_POOL_MAX': str(max(args.collectors, args.sentinels) + 2),
        'READINESS_REQUIRE_WORKERS': 'True', 'HA_WEB_READINESS': 'True', 'ENABLE_RATE_LIMIT': 'True',
        'DJANGO_TRUSTED_PROXY_IPS': args.proxy_cidr,
        'DB_CONN_MAX_AGE': '30', 'MONITOR_USE_CELERY': 'False',
    }
    if args.rehearsal:
        env.update(ENABLE_PHASE2_ENGINES='False', ASH_INTERVAL_SEC='10')
    sensitive = [secret_env(key, 'dbaiops-platform', key)
                 for key in ('DJANGO_SECRET_KEY', 'DB_MONITOR_SECRET_KEY', 'REDIS_PASSWORD', 'REDIS_SENTINEL_PASSWORD')]
    if args.rehearsal:
        sensitive.append(secret_env('HA_UAT_BROWSER_PASSWORD', 'dbaiops-platform', 'HA_UAT_BROWSER_PASSWORD'))
    sensitive.extend(secret_env(key, 'dbaiops-store-app', 'password')
                     for key in ('POSTGRES_PASSWORD', 'TIMESCALEDB_PASSWORD'))
    return {
        'name': 'backend', 'image': args.backend_image, 'command': command,
        'env': [dict(name=k, value=v) for k, v in env.items()] + sensitive,
        'resources': {'requests': {'cpu': '100m', 'memory': '128Mi'}},
        'volumeMounts': [{'name': 'platform-ca', 'mountPath': '/platform-ca', 'readOnly': True}],
        'securityContext': {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}},
    }


def pod(container):
    return {
        'automountServiceAccountToken': False,
        'securityContext': {'runAsNonRoot': True, 'seccompProfile': {'type': 'RuntimeDefault'}},
        'terminationGracePeriodSeconds': 60,
        'containers': [container],
    }


def backend_pod(container):
    spec = pod(container)
    spec['volumes'] = [{'name': 'platform-ca', 'secret': {'secretName': 'dbaiops-store-ca'}}]
    return spec


def deployment(name, template, replicas):
    selector = {'app': name}
    template = copy.deepcopy(template)
    template['topologySpreadConstraints'] = spread('app', name)
    template['affinity'] = {'podAntiAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': [{
        'labelSelector': {'matchLabels': selector}, 'topologyKey': NODES,
    }]}}
    return object_('Deployment', name, {
        'replicas': replicas, 'selector': {'matchLabels': selector},
        'strategy': {'type': 'RollingUpdate', 'rollingUpdate': {'maxSurge': 0, 'maxUnavailable': 1}},
        'template': {'metadata': {'labels': selector}, 'spec': template},
    }, 'apps/v1')


def probe(path, port):
    return {'httpGet': {'path': path, 'port': port,
                        'httpHeaders': [{'name': 'Host', 'value': 'localhost'},
                                        {'name': 'X-Forwarded-Proto', 'value': 'https'}]},
            'periodSeconds': 4, 'timeoutSeconds': 4, 'failureThreshold': 4}


def app(args):
    web = backend(args, ['/usr/bin/tini', '--', 'gunicorn', '--bind', '0.0.0.0:8000', '--workers', '2',
                        '--worker-class', 'gthread', '--threads', '8', '--worker-tmp-dir', '/dev/shm',
                        '--timeout', '90', 'dbmonitor.wsgi:application'])
    web.update(ports=[{'containerPort': 8000}], readinessProbe=probe('/readyz', 8000),
               livenessProbe=probe('/livez', 8000), startupProbe={**probe('/livez', 8000), 'failureThreshold': 30})
    web_pod = backend_pod(web)
    web_pod['securityContext']['runAsUser'] = 10001
    frontend = pod({'name': 'frontend', 'image': args.frontend_image, 'ports': [{'containerPort': 8080}],
                    'readinessProbe': probe('/', 8080), 'livenessProbe': probe('/', 8080),
                    'resources': {'requests': {'cpu': '30m', 'memory': '32Mi'}},
                    'securityContext': {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}}})
    frontend['securityContext']['runAsUser'] = 101
    result = [
        # Create the frontend's upstream DNS name before starting frontend pods.
        service('web', [('http', 8000)]),
        service('frontend', [('http', 8080)]),
        deployment('web', web_pod, 3),
        deployment('frontend', frontend, 3),
        disruption('web', {'app': 'web'}, 2),
        disruption('frontend', {'app': 'frontend'}, 2),
    ]
    roles = [('collector', 'start_monitor', list(range(args.shards))),
             ('sentinel', 'start_sentinel', list(range(args.shards))), ('pipeline', 'start_pipeline', [None])]
    for role, command, slots in roles:
        for shard in slots:
            flags = ['--shard-index', str(shard)] if shard is not None else []
            name = role if shard is None else f'{role}-{shard}'
            worker = backend_pod(backend(args, ['/usr/bin/tini', '--', 'python', 'manage.py', command,
                                                 '--standby', *flags]))
            worker['securityContext']['runAsUser'] = 10001
            result.extend([deployment(name, worker, 2), disruption(name, {'app': name}, 1)])
    return result


def bootstrap(args):
    commands = 'python manage.py migrate --noinput && python manage.py init_timeseries'
    if args.fresh:
        commands += ' && python manage.py init_roles && python manage.py init_playbooks'
    commands += (' && python manage.py shell -c "from monitor.healthcheck import PlatformHealthCheckView as V;'
                 ' assert V()._check_timescaledb()[\'status\'] == \'ok\'"')
    spec = backend_pod(backend(args, ['/bin/sh', '-ec', commands]))
    spec.update(restartPolicy='Never')
    spec['securityContext']['runAsUser'] = 10001
    return [object_('Job', args.job, {'backoffLimit': 2, 'template': {'spec': spec}}, 'batch/v1')]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('data', 'bootstrap', 'app'))
    parser.add_argument('--backend-image', default='dbaiops/backend:3.0.1')
    parser.add_argument('--frontend-image', default='dbaiops/frontend:3.0.1')
    parser.add_argument('--timescale-image', default='dbaiops/timescale:16.16-ts2.32.1')
    parser.add_argument('--host', required=True)
    parser.add_argument('--proxy-cidr', required=True, help='trusted cluster ingress/frontend CIDR')
    parser.add_argument('--storage-class')
    parser.add_argument('--cluster-domain', default='cluster.local')
    parser.add_argument('--database-size', default='200Gi')
    parser.add_argument('--shards', type=int, default=12, choices=range(2, 33), metavar='2..32')
    parser.add_argument('--collectors', type=int, default=8, choices=range(1, 33), metavar='1..32')
    parser.add_argument('--sentinels', type=int, default=16, choices=range(1, 33), metavar='1..32')
    parser.add_argument('--job', default='bootstrap-v301')
    parser.add_argument('--rehearsal', action='store_true', help='isolated HTTP lab with cheaper sample cadence')
    parser.add_argument('--fresh', action='store_true', help='initialize built-in roles and playbooks after migrations')
    args = parser.parse_args()
    if not all(re.fullmatch(r'[A-Za-z0-9.-]+', name) for name in (args.host, args.cluster_domain)):
        parser.error('--host and --cluster-domain must be DNS names')
    from ipaddress import ip_network
    try:
        ip_network(args.proxy_cidr)
    except ValueError:
        parser.error('--proxy-cidr must be a valid CIDR')
    resources = {'data': data, 'bootstrap': bootstrap, 'app': app}[args.phase](args)
    print(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': resources}, indent=2))


if __name__ == '__main__':
    main()
