"""Test that we only need the permissions which the registry service gives to a production user (is_root=False)."""

import json
import time
from collections.abc import Iterator

import pytest
import urllib3

from intersect_sdk_common import ControlPlaneConfig, ControlPlaneManager

USERNAME = 'common-test-limited-user'
PASSWORD = 'limited-password'  # noqa: S105 (only exists during this test)
API = 'http://127.0.0.1:15672/api'


@pytest.fixture
def limited_user() -> Iterator[None]:
    http = urllib3.PoolManager(
        headers=urllib3.make_headers(basic_auth='intersect_username:intersect_password'),
        # the management API can take longer to start than the broker itself
        retries=urllib3.Retry(total=8, backoff_factor=0.2),
    )

    def put(path: str, **body: object) -> None:
        response = http.request('PUT', f'{API}/{path}', body=json.dumps(body))
        assert response.status < 300, response.data

    put('exchanges/%2F/intersect-messages', type='topic', durable=True)
    put(f'users/{USERNAME}', password=PASSWORD, tags='')
    put(
        f'permissions/%2F/{USERNAME}',
        configure=r'^amq\.gen-.*$',
        write='.*',
        read=r'^(intersect-messages|amq\.gen-.*)$',
    )
    yield
    http.request('DELETE', f'{API}/users/{USERNAME}')


@pytest.mark.usefixtures('limited_user')
def test_temporary_subscription() -> None:
    received = []
    manager = ControlPlaneManager(
        [
            ControlPlaneConfig(
                protocol='amqp0.9.1',
                username=USERNAME,
                password=PASSWORD,
                port=5672,
                system_name='limited-system',
                is_root=False,
            )
        ]
    )
    topic = 'limited-system/limited-client/response'
    manager.add_subscription_channel(
        topic,
        {lambda payload, _content_type, _headers: received.append(payload)},
        persist=False,
        queue_name='limited-client',
    )
    manager.connect()
    try:
        time.sleep(1.0)
        manager.publish_message_bulk(topic, b'hello', 'text/plain', {'key': 'value'}, persist=False)
        time.sleep(1.0)
        assert received == [b'hello']
    finally:
        manager.disconnect()
