import io
import unittest
from unittest.mock import patch

import audit_official_sources as audit

class Headers:
    def get_content_type(self):
        return 'text/html'

class Response:
    status = 200
    url = 'https://dokuman.osym.gov.tr/test.pdf'
    headers = Headers()
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self): return b'<html><title>Erisim Engellendi</title></html>'

class SourceAuditTest(unittest.TestCase):
    def test_pdf_url_returning_200_html_is_parse_failure(self):
        with patch.object(audit.urllib.request, 'urlopen', return_value=Response()):
            result = audit.audit(Response.url)
        self.assertEqual(result['status'], 200)
        self.assertIsNone(result['http_error'])
        self.assertEqual(result['parse_error'], 'expected PDF; server returned non-PDF content')
        self.assertNotIn('pages', result)

    def test_invalid_pdf_is_parse_failure_after_http_success(self):
        response = Response()
        response.read = lambda: b'%PDF-1.7\ntruncated'
        with patch.object(audit.urllib.request, 'urlopen', return_value=response):
            result = audit.audit(Response.url)
        self.assertEqual(result['status'], 200)
        self.assertIsNone(result['http_error'])
        self.assertIsNotNone(result['parse_error'])

    def test_network_failure_is_not_an_empty_parse(self):
        with patch.object(audit.urllib.request, 'urlopen', side_effect=OSError('network down')):
            result = audit.audit(Response.url)
        self.assertIn('network down', result['http_error'])
        self.assertIsNone(result['parse_error'])
        self.assertNotIn('pages', result)

if __name__ == '__main__':
    unittest.main()
