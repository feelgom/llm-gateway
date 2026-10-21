import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import boto3
import httpx
import uvicorn
from anyio.from_thread import start_blocking_portal
from botocore.exceptions import ConnectionClosedError, EndpointConnectionError

from llm_gateway.lifecycle import Lifecycle
from llm_gateway.serve import HOOK_PREFIX, applications


def run(scenario: str, evidence: Path) -> None:
    for port in (8080, 8081):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', port))
    name = 'task9-' + uuid4().hex[:12]
    container = subprocess.check_output([
        'docker', 'run', '--rm', '-d', '--name', name, '-p', '127.0.0.1::8000',
        'amazon/dynamodb-local:3.3.0', '-jar', 'DynamoDBLocal.jar', '-inMemory', '-sharedDb',
    ], text=True, timeout=30).strip()
    old_env = dict(os.environ)
    servers = []
    observations = []
    try:
        port = subprocess.check_output(['docker', 'port', name, '8000/tcp'], text=True, timeout=10).strip().rsplit(':', 1)[1]
        endpoint = f'http://127.0.0.1:{port}'
        with tempfile.TemporaryDirectory(prefix='lifecycle-credentials-') as temporary:
            credentials = Path(temporary) / 'credentials'
            credentials.write_text('[default]\naws_access_key_id = localbefore\naws_secret_access_key = synthetic-before\n')
            credentials.chmod(0o600)
            for key in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN', 'AWS_PROFILE'):
                os.environ.pop(key, None)
            os.environ.update(AWS_SHARED_CREDENTIALS_FILE=str(credentials), AWS_CONFIG_FILE=str(Path(temporary)/'no-config'),
                              AWS_ENDPOINT_URL_DYNAMODB=endpoint, AWS_EC2_METADATA_DISABLED='true')
            session = boto3.Session(region_name='ap-northeast-1')
            db = session.resource('dynamodb', endpoint_url=endpoint)
            deadline = time.monotonic() + 30
            while True:
                try:
                    db.meta.client.list_tables()
                    break
                except (EndpointConnectionError, ConnectionClosedError):
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
            table = db.create_table(TableName='Pool', BillingMode='PAY_PER_REQUEST',
                KeySchema=[{'AttributeName':'pk','KeyType':'HASH'},{'AttributeName':'sk','KeyType':'RANGE'}],
                AttributeDefinitions=[{'AttributeName':'pk','AttributeType':'S'},{'AttributeName':'sk','AttributeType':'S'}])
            table.put_item(Item={'pk':'SLOT#0','sk':'META','generation':'generation-a','status':'provisioning','expiresAt':int(time.time())+28800})
            lifecycle = Lifecycle()
            api, hooks = applications(lifecycle)
            with start_blocking_portal() as portal:
                futures = []
                for app, listen in ((api,8080),(hooks,8081)):
                    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=listen, access_log=False, log_level='error'))
                    servers.append(server)
                    futures.append(portal.start_task_soon(server.serve))
                try:
                    with httpx.Client(timeout=5) as client:
                        deadline = time.monotonic()+10
                        while not all(server.started for server in servers):
                            if time.monotonic()>deadline:
                                raise TimeoutError('HTTP server startup')
                            time.sleep(0.01)

                        def hook(name: str, body: str | None = None, expected: int = 200) -> None:
                            response = client.post('http://127.0.0.1:8081'+HOOK_PREFIX+'/'+name,
                                content=body, headers={'content-type':'application/json'})
                            observations.append({'hook':name,'status':response.status_code,'expected':expected})
                            assert response.status_code == expected, response.text

                        def readiness(expected: int) -> None:
                            response=client.get('http://127.0.0.1:8080/health/ready')
                            observations.append({'api':'/health/ready','status':response.status_code,'expected':expected})
                            assert response.status_code == expected

                        payload=json.dumps({'slot':0,'generation':'generation-a','config':{'poolTable':'Pool','controlTable':'Control','ledgerTable':'Ledger','region':'ap-northeast-1'}})
                        request=json.dumps({'microvmId':'mvm-fixture-a','runHookPayload':payload})
                        readiness(503)
                        hook('ready'); hook('validate')
                        assert lifecycle.clients is None
                        assert lifecycle.payload is None and lifecycle.microvm_id is None
                        observations.append({'snapshot_clients_absent':True,'snapshot_identity_absent':True})
                        hook('run',request)
                        readiness(200)
                        isolated=client.post('http://127.0.0.1:8080'+HOOK_PREFIX+'/suspend')
                        assert isolated.status_code == 404
                        observations.append({'hook_on_api_listener':isolated.status_code})
                        original=lifecycle.clients
                        assert original is not None
                        assert portal.call(original.http.get, 'http://127.0.0.1:8080/health/ready').status_code == 200
                        original.cache['canary']='must-disappear'
                        first=table.get_item(Key={'pk':'SLOT#0','sk':'META'},ConsistentRead=True)['Item']
                        assert first['microvmId']=='mvm-fixture-a'
                        assert first['runtimeInstanceId']==original.instance_id
                        hook('suspend'); readiness(503)
                        assert original.http.is_closed
                        assert not original.cache
                        credentials.write_text('[default]\naws_access_key_id = localafter\naws_secret_access_key = synthetic-after\n')
                        hook('resume'); readiness(200)
                        resumed=lifecycle.clients
                        assert resumed is not None
                        assert resumed.instance_id != original.instance_id
                        assert resumed.http is not original.http and not resumed.http.is_closed
                        assert portal.call(resumed.http.get, 'http://127.0.0.1:8080/health/ready').status_code == 200
                        assert resumed.session is not original.session and not resumed.cache
                        refreshed=resumed.session.get_credentials()
                        assert refreshed is not None and refreshed.access_key=='localafter'
                        second=table.get_item(Key={'pk':'SLOT#0','sk':'META'},ConsistentRead=True)['Item']
                        assert second['runtimeInstanceId']==resumed.instance_id
                        observations.append({'fresh_credentials':True,'old_http_closed':True,'http_recreated':True,'cache_empty':True,'instance_id_rotated':True,'ddb_reregistered':True})
                        if scenario=='stale-generation-and-expired-connection':
                            table.update_item(Key={'pk':'SLOT#0','sk':'META'},UpdateExpression='SET generation = :g, microvmId = :vm',ExpressionAttributeValues={':g':'generation-b',':vm':'mvm-replacement'})
                            hook('run',request,503); readiness(503)
                            current=table.get_item(Key={'pk':'SLOT#0','sk':'META'},ConsistentRead=True)['Item']
                            assert current['generation']=='generation-b' and current['microvmId']=='mvm-replacement'
                            hook('resume',expected=503); readiness(503)
                            hook('run','{malformed',503); readiness(503)
                            hook('run','x'*8193,413); readiness(503)
                            observations.append({'stale_write_blocked':True,'failure_traffic_disabled':True,'malformed_rejected':True})
                        hook('terminate'); readiness(503)
                        hook('resume',expected=503); readiness(503)
                finally:
                    portal.call(lifecycle.close)
                    for server in servers:
                        server.should_exit=True
                    for future in futures:
                        future.result(timeout=10)
            db.meta.client.close()
    finally:
        os.environ.clear(); os.environ.update(old_env)
        subprocess.run(['docker','rm','-f',name],check=True,capture_output=True,timeout=15)
        cleanup={'container':container,'container_removed':True,'ports_closed':{}}
        for port in (8080,8081):
            with socket.socket() as probe:
                closed=probe.connect_ex(('127.0.0.1',port)) != 0
                cleanup['ports_closed'][str(port)]=closed
                assert closed
        (evidence/'cleanup.json').write_text(json.dumps(cleanup,indent=2))
    filename='hooks.json' if scenario=='lifecycle-hooks' else 'hook-failure.json'
    (evidence/filename).write_text(json.dumps({'fixture':'DynamoDB Local + synthetic credential file; production API/hook listeners','observations':observations},indent=2))
