import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gameser_login import provider_login_status, start_provider_login


class LoginTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = root
        self.cli = Path(root) / 'vendor-cli'
        self.cli.touch(mode=0o700)
        self.config = Path(root) / 'profile'
        self.config.mkdir(mode=0o700)
        self.settings = {
            'baidu_cli_path': str(self.cli),
            'baidu_config_dir': str(self.config),
            'quark_cli_path': str(self.cli),
            '_cloud_env': {'HOME': root, 'PATH': '/usr/bin:/bin', 'BDUSS': 'must_not_pass'},
            '_cloud_identity': (1000, 1000),
        }

    @patch('gameser_login.run_cli')
    def test_baidu_only_reports_local_profile(self, cli):
        cli.side_effect = ['BaiduPCS-Go version v4.0.2\n', '当前帐号 uid: 123456, 用户名: must_not_leak\n']
        status = provider_login_status('baidu', self.settings)
        self.assertEqual(status['state'], 'profile_detected')
        self.assertNotIn('must_not_leak', json.dumps(status))
        self.assertNotIn('123456', json.dumps(status))
        self.assertEqual(cli.call_args.args[0], [str(self.cli), 'who'])
        self.assertEqual(cli.call_args.kwargs['env']['BAIDUPCS_GO_CONFIG_DIR'], str(self.config))
        self.assertNotIn('BDUSS', cli.call_args.kwargs['env'])
        self.assertEqual(cli.call_args.kwargs['identity'], (1000, 1000))

    @patch('gameser_login.run_cli')
    def test_baidu_zero_uid_is_not_signed_in(self, cli):
        cli.side_effect = ['BaiduPCS-Go version v4.0.2\n', '当前帐号 uid: 0, 用户名: \n']
        self.assertEqual(provider_login_status('baidu', self.settings)['state'], 'not_signed_in')

    @patch('gameser_login.run_cli')
    def test_quark_reports_success_without_account_metadata(self, cli):
        cli.side_effect = ['1.0.26-b8b542bf\n', json.dumps({
            'type': 'result', 'action': 'get-user-info', 'code': 0,
            'data': {'nickname': 'must_not_leak', 'token': 'must_not_leak'},
        })]
        status = provider_login_status('quark', self.settings)
        self.assertEqual(status['state'], 'signed_in')
        self.assertEqual(set(status), {'provider', 'state', 'message'})
        self.assertNotIn('must_not_leak', json.dumps(status))

    @patch('gameser_login.run_cli')
    def test_quark_unknown_failure_is_not_mislabeled_as_logged_out(self, cli):
        cli.side_effect = ['1.0.26-b8b542bf\n', ValueError('must_not_leak')]
        status = provider_login_status('quark', self.settings)
        self.assertEqual(status['state'], 'unavailable')
        self.assertNotIn('must_not_leak', json.dumps(status))

    @patch('gameser_login.run_cli')
    def test_contradictory_results_do_not_confirm_quark_login(self, cli):
        apparent_success = json.dumps({'type': 'result', 'action': 'get-user-info', 'code': 0, 'data': {}})
        cli.side_effect = ['1.0.26-b8b542bf\n', apparent_success + '\n' + apparent_success]
        self.assertEqual(provider_login_status('quark', self.settings)['state'], 'unavailable')

    @patch('gameser_login.run_cli')
    @patch('gameser_login.os.geteuid', return_value=0)
    def test_root_without_identity_never_invokes_configured_binary(self, _, cli):
        self.settings.pop('_cloud_identity')
        self.assertEqual(provider_login_status('quark', self.settings)['state'], 'unavailable')
        self.assertEqual(start_provider_login('quark', self.settings)['state'], 'manual_required')
        cli.assert_not_called()

    @patch('gameser_login.run_cli', return_value='1.0.27\n')
    def test_version_mismatch_prevents_status_or_login(self, cli):
        for operation in (provider_login_status, start_provider_login):
            self.assertEqual(operation('quark', self.settings)['state'], 'unsupported_version')
        self.assertEqual([call.args[0][1] for call in cli.call_args_list], ['--version', '--version'])

    @patch('gameser_login.run_cli', return_value='1.0.26-b8b542bf\n')
    def test_start_returns_manual_instructions_without_dispatching_login(self, cli):
        status = start_provider_login('quark', self.settings)
        self.assertEqual(status['state'], 'manual_required')
        self.assertNotIn(self.root, json.dumps(status))
        cli.assert_called_once()
        self.assertEqual(cli.call_args.args[0], [str(self.cli), '--version'])

    @patch('gameser_login.run_cli')
    def test_bad_configuration_and_unknown_provider_never_run_cli(self, cli):
        self.assertEqual(start_provider_login('baidu', {})['state'], 'not_configured')
        for provider in ('115', ['quark']):
            with self.assertRaisesRegex(ValueError, '^Unsupported login provider[.]$'):
                provider_login_status(provider, self.settings)
        cli.assert_not_called()
