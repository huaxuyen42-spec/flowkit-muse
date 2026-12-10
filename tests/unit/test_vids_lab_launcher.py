"""Offline A1 checks. Run: python -m unittest tests.unit.test_vids_lab_launcher."""
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from agent.api.production import router
from agent.services import vids_lab_launcher as lab


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.probe = patch.object(lab, '_probe', return_value='offline').start()
        self.spawn = patch.object(lab.subprocess, 'Popen').start()
        self.spawn.return_value.poll.return_value = None
        patch.object(lab.Path, 'is_file', return_value=True).start()
        patch.object(lab, '_process', None).start()
        patch.object(lab, '_started_at', 0).start()
        self.addCleanup(patch.stopall)

    def test_concurrent_clicks_spawn_fixed_bat_once(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(lambda _: lab.start(), range(8)))
        self.assertTrue(all(v['state'] == 'starting' for v in values))
        self.spawn.assert_called_once()
        args, kwargs = self.spawn.call_args
        self.assertEqual(args, (f'cmd.exe /d /s /c ""{lab.LAB_BAT}""',))
        self.assertEqual(kwargs['cwd'], str(lab.LAB_BAT.parent))
        self.assertEqual(kwargs['creationflags'], lab.subprocess.CREATE_NEW_CONSOLE)
        self.assertNotIn('8091', str(self.spawn.call_args))

    def test_ready_blocked_and_read_only_status_never_spawn(self):
        self.assertEqual(lab.status()['state'], 'offline')
        for state in ['ready', 'blocked']:
            self.probe.return_value = state
            self.assertFalse(lab.start()['can_start'])
        self.spawn.assert_not_called()

    def test_timeout_retains_live_launcher_guard_then_safe_retry(self):
        lab.start()
        lab._started_at -= 46
        value = lab.start()
        self.assertEqual(value['state'], 'failed')
        self.assertFalse(value['can_start'])
        self.spawn.assert_called_once()
        self.spawn.return_value.poll.return_value = 1
        self.assertTrue(lab.status()['can_start'])
        lab.start()
        self.assertEqual(self.spawn.call_count, 2)

    def test_missing_bat_and_spawn_error_allow_safe_retry(self):
        with patch.object(lab.Path, 'is_file', return_value=False):
            self.assertEqual(lab.start()['state'], 'failed')
        self.spawn.assert_not_called()
        self.spawn.side_effect = OSError('test only')
        self.assertTrue(lab.start()['can_start'])
        self.assertIsNone(lab._process)


class ProbeTests(unittest.TestCase):
    def test_only_refused_port_is_offline(self):
        for error, state in [(ConnectionRefusedError(), 'offline'), (TimeoutError(), 'blocked'),
                             (ConnectionResetError(), 'blocked')]:
            with patch.object(lab.socket, 'create_connection', side_effect=error) as connect:
                self.assertEqual(lab._probe(), state)
                connect.assert_called_once_with(('127.0.0.1', 8088), timeout=3)

    def test_health_identity_unhealthy_wrong_service_and_timeout(self):
        with patch.object(lab.socket, 'create_connection'), patch.object(lab.httpx, 'Client') as client:
            response = client.return_value.__enter__.return_value.get.return_value
            response.status_code = 200
            for data, state in [({'service': 'video_farm_studio', 'status': 'healthy'}, 'ready'),
                                ({'service': 'other', 'status': 'healthy'}, 'blocked'),
                                ({'service': 'video_farm_studio', 'status': 'unhealthy'}, 'blocked')]:
                response.json.return_value = data
                self.assertEqual(lab._probe(), state)
            response.json.side_effect = ValueError()
            self.assertEqual(lab._probe(), 'blocked')
            client.return_value.__enter__.return_value.get.side_effect = httpx.ReadTimeout('test')
            self.assertEqual(lab._probe(), 'blocked')


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_internal_ui_fence_and_no_arbitrary_launcher_input(self):
        app = FastAPI()
        app.include_router(router, prefix='/api')
        transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 1234))
        good = {'Origin': 'http://127.0.0.1:5173', 'X-FlowKit-UI': 'hybrid-lab'}
        with patch.object(lab, 'start', return_value={'state': 'starting'}) as start, \
                patch.object(lab, 'status', return_value={'state': 'offline'}) as status:
            async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:8110') as client:
                for headers in [{}, {'Origin': good['Origin']}, {**good, 'Origin': 'https://evil.test'},
                                {**good, 'Origin': 'http://localhost.evil.test:5173'},
                                {**good, 'Origin': 'http://127.0.0.1:15173'},
                                {**good, 'Sec-Fetch-Site': 'cross-site'}]:
                    self.assertEqual((await client.post('/api/production/vids/lab/start', headers=headers)).status_code, 403)
                self.assertEqual((await client.post('/api/production/vids/lab/start', headers=good, json={'bat': 'evil.bat'})).status_code, 422)
                start.assert_not_called()
                self.assertEqual((await client.get('/api/production/vids/lab', headers=good)).json()['state'], 'offline')
                start.assert_not_called()
                self.assertEqual((await client.post('/api/production/vids/lab/start', headers=good)).json()['state'], 'starting')
                start.assert_called_once()
                status.assert_called_once()
                self.assertEqual((await client.post('http://evil.test/api/production/vids/lab/start', headers=good)).status_code, 403)
            remote = httpx.ASGITransport(app=app, client=('192.168.1.5', 1234))
            async with httpx.AsyncClient(transport=remote, base_url='http://127.0.0.1:8110') as client:
                self.assertEqual((await client.post('/api/production/vids/lab/start', headers=good)).status_code, 403)
            start.assert_called_once()


if __name__ == '__main__':
    unittest.main()
