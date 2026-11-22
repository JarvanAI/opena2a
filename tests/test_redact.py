import unittest


class RedactTests(unittest.TestCase):
    def test_redacts_addresses_and_preserves_allowed_domains_case_insensitively(self):
        from opena2a.redact import redact_emails, redact_lines

        first = 'fixture+tag' + '@' + 'mail.invalid'
        second = 'fixture.name' + '@' + 'subdomain.fixture.invalid'
        allowed = 'noreply@anthropic.com Fixture@Example.COM fixture@users.noreply.github.com'
        self.assertEqual(redact_emails(f'Error ({first}), account {second}. {allowed}'),
                         f'Error (<email>), account <email>. {allowed}')
        self.assertEqual(redact_lines(iter((first, allowed, second))), ('<email>', allowed, '<email>'))

    def test_external_command_error_redacts_text_exposed_as_a_diagnostic(self):
        from opena2a.runner import CommandError

        email = 'fixture.user' + '@' + 'fixture.invalid'
        error = CommandError(f'Account {email} could not be verified')
        self.assertEqual(error.code, 'Account <email> could not be verified')
        self.assertEqual(str(error), error.code)
        self.assertEqual(CommandError('timeout').code, 'timeout')
